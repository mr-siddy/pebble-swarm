"""Hidden tests in whole rounds: the real runner, database and git. Only the agents and the judge's containers are played."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from uuid import UUID, uuid4

import pytest

from swarm import environment, faults, proof, requirements, store
from swarm.proof import Run
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_choosing import lab, says  # noqa: F401 - fixture
from tests.test_requirements import gives, part, swarm  # noqa: F401 - fixture
from tests.test_runner import Clock, new_runner, run

FAILED = "rejected:proof"
MOVES = "SECRET-TEST def test_moves(call): assert call('chess:moves')"
WROTE = {"test_r1.py": MOVES}
START = {"command": "make run", "url": "http://localhost:1"}


class Judge:
    """What the hidden tests find: on the unchanged project `before`, and on a patch with `good` in it they pass."""

    def __init__(self, good=b"good", before="failed") -> None:
        self.good, self.before, self.calls = good, before, []

    def __call__(self, patch, tests, runs):
        self.calls.append((bool(patch), sorted(tests), runs))
        if patch and self.good in patch:
            return dict.fromkeys(tests, ("passed",) * runs)
        return dict.fromkeys(tests, ("failed" if patch else self.before,) * 3)


def begin(swarm, *wrote, judge=None):  # noqa: F811
    """`wrote`: what each turn of who writes the tests leaves; None: it breaks down."""
    swarm.work.tests, swarm.work.proofs = list(wrote or [WROTE]), []
    swarm.lab.runner.grader.proofs = judge = judge or Judge()
    return judge


def builds(**does):
    return {"Do the cart.": {"cart.py": "good\n"}, **does}


REPAIRED = {"Do the cart.": {"cart.py": "1\n"}, "Your result was tested": {"cart.py": "good\n"}}


def receipt(swarm):  # noqa: F811
    return swarm.db.execute("SELECT payload FROM receipts WHERE job_id = %s", (swarm.job,)).fetchone()["payload"]


def test_a_right_result_is_proven(swarm):  # noqa: F811
    judge = begin(swarm)
    d = swarm.round("Make a shop", gives(part("cart")), does=builds())
    assert d["card"]["tag"] == "proven" == d["card"]["requirements"][0]["state"] == swarm.wishes[0]["state"]
    assert sorted(a["role"] for a in d["attempts"] if a["kind"] == "explore") == ["proof", "route", "work"] and len(swarm.lab.agents()) == 2
    assert judge.calls == [(False, [1], 3), (True, [1], 1), (True, [1], 1)]                     # on the project, the result, and at the end
    [turn] = swarm.work.proofs
    assert turn["agent_id"] is None and turn["talk"] is None and sorted(turn["found"]) == ["conftest.py", "proof.json"] and "Do the cart." not in turn["prompt"]
    assert receipt(swarm)["proven"] == {"proven": 1, "of": 1} and "can it be started?" not in turn["prompt"] and "There is no `app`" in turn["prompt"]
    assert receipt(swarm)["requirements"] == [{"n": 1, "words": "Make a shop", "proof": "test", "state": "proven", "why": ""}]


def test_who_writes_tests_hears_how_the_project_is_started_if_it_is_known(swarm):  # noqa: F811
    begin(swarm)
    swarm.round("Make a shop", gives(part("cart"), start=START), does=builds())
    assert "- `app`: the address of the running project" in swarm.work.proofs[0]["prompt"] and "There is no `app`" not in swarm.work.proofs[0]["prompt"]


def test_what_each_turn_ran_with_is_kept(swarm):  # noqa: F811
    begin(swarm)
    swarm.round("Make a shop", gives(part("cart"), check=True), does=builds())
    kept = {r["role"]: r["result"] for r in swarm.db.execute("SELECT t.role, a.result FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s AND t.kind = 'explore'", (swarm.job,)).fetchall()}
    by = {x["role"]: x["prompt"] for x in swarm.work.seen}
    assert {k: r.get("prompt_sha256") for k, r in kept.items()} == {"route": hashlib.sha256(by["route"].encode()).hexdigest(), "work": hashlib.sha256(by["work"].encode()).hexdigest(),
                                                                   "proof": None, "check": None}          # it would confirm a guess about a hidden test


def test_a_repair_is_told_only_what_can_be_seen(swarm):  # noqa: F811
    begin(swarm)
    d = swarm.round("Make a shop", gives(part("cart")), does=REPAIRED)
    assert d["card"]["tag"] == "proven" and swarm.who() == ["Orchestrator", "Flint", "Flint"]
    assert "Requirement 1 is not met: it works\n" in swarm.work.seen[2]["prompt"]
    assert [(e["stage"], e["verdict"]) for e in d["evidence"] if e["verdict"] == FAILED] == [("screen", FAILED)]


def test_what_stays_wrong_is_a_failure_that_can_be_taken(swarm):  # noqa: F811
    begin(swarm)
    d = swarm.round("Make a shop", gives(part("cart")), does={"Do the cart.": {"cart.py": "1\n"}}, outcome="rejected")
    assert (d["reason"], d["card"]["tag"], swarm.wishes[0]["state"], swarm.wishes[0]["why"]) == (FAILED, "failed", "failed", "it works") and d["frozen_digest"]
    assert swarm.who().count("Flint") == 3 and swarm.now().unproven == ()               # the project did not get it


def test_a_result_that_failed_before_is_never_accepted(swarm):  # noqa: F811
    """The best that failed goes to the final check. If it passes there, the round failed all the same."""
    begin(swarm)
    grader = swarm.lab.runner.grader
    grade = grader.grade
    grader.grade = lambda task, patch, mode, **kw: grade(task, patch.replace(b"WRONG", b"") if mode == "final" else patch, mode, **kw)  # noqa: F811
    d = swarm.round("Make a shop", gives(part("cart")), does={"Do the cart.": {"cart.py": "WRONG good\n"}, "Your result was tested": {"cart.py": "WRONG good 2\n"}}, outcome="rejected")
    assert d["reason"] == "rejected:correctness" == receipt(swarm)["verdict"] and d["card"]["tag"] == "failed" and receipt(swarm)["outcome"] == "rejected"


@pytest.mark.parametrize("wrote,before,turns,why", [
    ([WROTE, WROTE], "passed", 2, proof.BEFORE), ([WROTE, WROTE], "error", 2, proof.USELESS), ([None, None], "failed", 2, proof.NOBODY),
    ([{}], "failed", 1, proof.LEFT_OUT), ([WROTE, None, None], "slow", 3, proof.USELESS)])
def test_without_a_proof_it_is_unproven(swarm, wrote, before, turns, why):  # noqa: F811
    judge = begin(swarm, *wrote, judge=Judge(before=before))
    d = swarm.round("Make a shop", gives(part("cart")), does=builds())
    assert (d["card"]["tag"], swarm.wishes[0]["state"], swarm.wishes[0]["why"], len(swarm.work.proofs)) == ("unproven", "unproven", why, turns)
    assert not any(patch for patch, *_ in judge.calls)


def test_what_is_of_no_use_is_put_right(swarm):  # noqa: F811
    two = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it works"}, {"id": 2, "words": "Make", "proof": "keeps", "expect": "stays"}]
    begin(swarm, {"test_r1.py": "SECRET bad", "test_r2.py": "SECRET keeps"}, {"test_r1.py": "SECRET better", "test_r2.py": "SECRET spoilt"},
          judge=lambda patch, tests, runs: {n: ("passed" if patch or n == 2 else "failed" if b"better" in t else "error",) * 3 for n, t in tests.items()})
    d = swarm.round("Make a shop", gives(part("cart", requirements=[1, 2]), requirements=two), does=builds())
    assert d["card"]["tag"] == "proven" and len(swarm.work.proofs) == 2
    back = swarm.work.proofs[1]
    assert back["found"]["test_r1.py"] == b"SECRET bad" and "Requirement 1: It has to fail with an assertion" in back["prompt"] and "Requirement 2:" not in back["prompt"]
    [digest] = proof.of_round(swarm.db, UUID(swarm.job))
    assert proof.unpack(swarm.lab.runner.objects.get(digest)) == {1: b"SECRET better", 2: b"SECRET keeps"}             # what was good stays


def test_a_test_that_changes_its_answer_decides_nothing(swarm):  # noqa: F811
    begin(swarm, judge=lambda patch, tests, runs: dict.fromkeys(tests, ("failed", "passed", "failed") if patch else ("failed",) * 3))
    d = swarm.round("Make a shop", gives(part("cart")), does=builds())
    assert (d["outcome"], d["card"]["tag"], swarm.wishes[0]["why"]) == ("accepted", "unproven", proof.FLAKY)


def test_only_whole_results_are_held_against_them(swarm):  # noqa: F811
    judge = begin(swarm)
    d = swarm.round("Make a shop", gives(part("cart", area=["a/**"]), part("page", area=["b/**"])), does=builds(**{"Do the page.": {"b.py": "2\n"}}))
    assert d["card"]["tag"] == "proven" and judge.calls == [(False, [1], 3), (True, [1], 1), (True, [1], 1)]


def test_only_a_whole_result_waits_for_who_writes_them(swarm):  # noqa: F811
    judge, gate, one = begin(swarm), threading.Event(), swarm.lab
    play = one.runner.session_fn

    def slow(sandbox, db_url, spec, **kw):
        if spec.tests:
            assert gate.wait(60)
        return play(sandbox, db_url, spec, **kw)
    one.runner.session_fn = slow
    play.route, play.seen, play.does, play.says = [gives(part("cart"), part("page", after=["cart"]))], [], builds(), {}
    job = one.say("Make a shop")
    for _ in range(4000):
        one.runner.step()
        rows = swarm.db.execute("SELECT t.role, t.wave, a.state, EXISTS (SELECT 1 FROM evidence e WHERE e.job_id = a.job_id AND e.artifact_digest = a.output_digest) AS seen "
                                "FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s", (job,)).fetchall()
        if any(r["wave"] == 2 and r["seen"] for r in rows):
            break
    for _ in range(20):
        one.runner.step()
    assert store.job_row(swarm.db, UUID(job))["state"] == "open" and judge.calls == [] and [r["role"] for r in rows if r["state"] == "running"] == ["proof"]
    gate.set()
    run(swarm.db, one.runner, job, max_steps=2000)
    d = one.client.get(f"/jobs/{job}/detail").json()
    assert (d["outcome"], d["card"]["tag"], one.runner.errors) == ("accepted", "proven", [])


def test_a_good_result_is_not_lost_because_its_tests_take_long(swarm):  # noqa: F811
    """Shortly before the end the round no longer waits: the final check runs them again."""
    judge, gate, one = begin(swarm), threading.Event(), swarm.lab
    prove, calls = one.runner.grader.prove, []

    def slow(task, patch, *a, **kw):  # noqa: F811
        calls.append(bool(patch))
        if calls == [False, True]:
            assert gate.wait(60)
        return prove(task, patch, *a, **kw)
    one.runner.grader.prove = slow
    play = one.runner.session_fn
    play.route, play.seen, play.does, play.says = [gives(part("cart"))], [], builds(), {}
    job = one.say("Make a shop")
    for _ in range(4000):
        one.runner.step()
        if calls == [False, True]:
            break
    row = store.job_row(swarm.db, UUID(job))
    assert calls == [False, True] and row["state"] == "open"
    one.runner.clock.advance((row["deadline"] - one.runner.clock()).total_seconds() - 30)
    run(swarm.db, one.runner, job, max_steps=2000)
    gate.set()
    d = one.client.get(f"/jobs/{job}/detail").json()
    assert (d["outcome"], d["card"]["tag"]) == ("accepted", "proven") and len(judge.calls) >= 2


@pytest.mark.parametrize("whose", ["its own", "another round's"])
def test_the_final_check_does_not_miss_the_end_because_others_take_long(swarm, whose):  # noqa: F811
    begin(swarm)
    gate, one = threading.Event(), swarm.lab
    object.__setattr__(one.runner.config, "check_workers", 1)
    prove, calls = one.runner.grader.prove, []

    def slow(task, patch, *a, **kw):  # noqa: F811
        calls.append(bool(patch))
        if calls == [False, True]:
            assert gate.wait(60)
        return prove(task, patch, *a, **kw)
    one.runner.grader.prove = slow
    play = one.runner.session_fn
    play.route, play.seen, play.does, play.says = [gives(part("cart"))], [], builds(), {}
    job = one.say("Make a shop")
    for _ in range(4000):
        one.runner.step()
        if calls == [False, True]:
            break
    if whose != "its own":
        [check] = [c for c in one.runner._checks.values() if not c.future.done()]
        check.job_id = uuid4()
    one.runner.clock.advance((store.job_row(swarm.db, UUID(job))["deadline"] - one.runner.clock()).total_seconds() - 100)
    for _ in range(200):
        one.runner.step()
        if store.job_row(swarm.db, UUID(job))["state"] == "closed":
            break
        time.sleep(0.01)
    gate.set()
    one.runner.clock.advance(101)
    run(swarm.db, one.runner, job, max_steps=2000)
    d = one.client.get(f"/jobs/{job}/detail").json()
    assert (d["outcome"], d["card"]["tag"]) == ("accepted", "proven"), d["reason"]


def test_a_crash_at_any_place_changes_nothing(swarm, monkeypatch):  # noqa: F811
    left, real, one = [0], faults.point, swarm.lab
    play, grader = one.runner.session_fn, one.runner.grader

    def point(name):
        left[0] -= 1
        if left[0] == 0:
            raise faults.FaultInjected(name)
        real(name)
    monkeypatch.setattr(faults, "point", point)
    for nth in range(1, 100):
        begin(swarm, *[WROTE] * 4)
        play.route, play.seen, play.does, play.says = [gives(part("cart"))] * 3, [], {"Do the cart.": {"cart.py": f"good {nth}\n"}}, {}
        left[0] = 10_000
        job = one.say("Make a shop")
        left[0] = nth
        crashed = True
        try:
            run(swarm.db, one.runner, job, max_steps=2000)
            crashed = left[0] <= 0
        except faults.FaultInjected:
            pass
        left[0] = 10_000
        if crashed:
            one.runner.close()
            one.runner = new_runner(one.runner.config.home, Clock(one.runner.clock()), grader, play)
            one.runner.recover()
            run(swarm.db, one.runner, job, max_steps=2000)
        d = one.client.get(f"/jobs/{job}/detail").json()
        assert (d["outcome"], (d["card"] or {}).get("tag")) == ("accepted", "proven"), (nth, crashed, d["state"], d["reason"], d["attempts"], one.runner.errors)
        assert [e["stage"] for e in d["evidence"]].count("final") == 1
        if not crashed:
            break
    assert 10 < nth < 99


def test_a_checker_takes_a_proof_away_and_adds_one(swarm):  # noqa: F811
    """What it leaves is stored as here, by the runner."""
    begin(swarm)
    swarm.round("Make a shop", gives(part("cart")), does=builds())
    job, db = UUID(swarm.job), swarm.db
    [own], before = proof.of_round(db, job), proof.now(db, job, {})
    found = proof.detail(before, [proof.ProofRun({1: (Run("passed"),)})], "pass")
    assert found["requirements"]["1"]["state"] == "proven" and not proof.stale(found, before)
    more = swarm.lab.runner.objects.put(proof.pack({"test_r1.py": b"another"}, [1]))
    store.put_artifact(db, job, more, "proof", [], None, label="private")
    store.record_evidence(db, job, more, "proof", proof.CONFIRMED, {}, "v")
    now = proof.now(db, job, {})
    assert proof.of_round(db, job) == (own, more) and proof.stale(found, now)
    runs = [proof.ProofRun({1: (Run("passed"),)}), proof.ProofRun({1: (Run("failed"),) * 3})]
    assert proof.detail(now, runs, "pass")["requirements"]["1"] == {"state": "failed", "why": "it works"}
    db.execute("UPDATE tasks SET role = 'check' WHERE job_id = %s AND role = 'work'", (job,))
    db.execute("UPDATE attempts SET result = result || '{\"proof_wrong\": [1, \"2\", true]}' WHERE job_id = %s AND state = 'succeeded'", (job,))
    last = proof.now(db, job, {})
    assert proof.withdrawn(db, job) == {1: {own, more}} and last.sets == () and proof.stale(found, last)
    assert proof.detail(last, [], "pass")["requirements"]["1"] == {"state": "unproven", "why": proof.WITHDRAWN}
    failed = proof.detail(now, runs, "pass")
    assert proof.stands(failed, now) and not proof.stands(failed, last)


# ---- how the project is started, and its picture ----

def kept(swarm):  # noqa: F811
    return environment.start_of(swarm.db, UUID(swarm.lab.id))


def test_a_start_that_works_is_kept(swarm):  # noqa: F811
    begin(swarm)
    grader = swarm.lab.runner.grader
    grader.start = False
    swarm.round("Make a shop", gives(part("cart"), start=START), does=builds())
    assert grader.started == ["make run"] and kept(swarm) is None                  # tried once, for the final check: no test needs it
    assert json.loads(swarm.work.proofs[0]["found"]["proof.json"]) == {"start": "make run", "url": START["url"]}
    grader.start, grader.started = True, []
    begin(swarm)
    swarm.round("Make a shop now", gives(part("cart"), start=START, words="shop now"), does={"Do the cart.": {"x.py": "good\n"}})
    assert grader.started == ["make run"] and kept(swarm) == environment.Start("make run", START["url"])
    # an older one that still works is not replaced
    begin(swarm)
    swarm.round("Make a shop big", gives(part("cart"), start={"command": "make big"}, words="shop big"), does={"Do the cart.": {"y.py": "good\n"}})
    assert "make big" not in grader.started and kept(swarm).command == "make run"


def old_start(swarm, command="make old", works=("make run",), passes=("make run",), proof_="test"):  # noqa: F811
    """A project with an older start. `works`: what starts it; `passes`: with which of these the test passes, also before the work."""
    swarm.round("What is it?", says(do="answer"), outcome="no_candidate")
    environment.keep_start(swarm.db, UUID(swarm.lab.id), environment.Start(command, START["url"]))
    begin(swarm, {"test_r1.py": "SECRET def test_a(app): assert get(app)"}, {"test_r1.py": "SECRET def test_a(app): assert get(app)"})
    grader, tried = swarm.lab.runner.grader, []

    def starts(task, patch, start, env=None):  # noqa: F811
        return {"command": start.command, "url": start.url, "started": start.command in works, "tail": ""}

    def prove(task, patch, tests, wanted, env=None, *, runs=1, shot=False):  # noqa: F811
        start = env.recipe.start.command
        tried.append((bool(patch), start))
        one = Run("unable", app=True) if start not in works else Run("passed" if start in passes or patch else "failed")
        return proof.ProofRun({r.id: (one,) * (runs if one.kind == "passed" else 3) for r in wanted}, start in works)
    grader.starts, grader.prove = starts, prove
    return tried


@pytest.mark.parametrize("works", [("make run",), ("make old", "make run")], ids=["the old one is stale", "both work"])
def test_a_start_that_no_longer_works_hides_nothing(swarm, works):  # noqa: F811
    """The test passes on the project as it was, if that is started as the plan says."""
    tried = old_start(swarm, works=works)
    d = swarm.round("Make a shop", gives(part("cart"), start=START), does=builds())
    assert (d["card"]["tag"], swarm.wishes[0]["why"]) == ("unproven", proof.BEFORE)
    assert (False, "make old") in tried and (False, "make run") in tried and kept(swarm).command == works[0]


def test_something_new_is_proven_also_if_the_start_changes(swarm):  # noqa: F811
    tried = old_start(swarm, passes=())
    d = swarm.round("Make a shop", gives(part("cart"), start=START), does=builds())
    assert d["card"]["tag"] == "proven" and {x for x in tried if x[0]} == {(True, "make run")}


def test_a_start_of_a_result_that_is_not_accepted_is_not_kept(swarm):  # noqa: F811
    begin(swarm)
    swarm.round("Make a shop", gives(part("cart"), start=START), does={"Do the cart.": {"cart.py": "1\n"}}, outcome="rejected")
    assert kept(swarm) is None


def test_what_swarm_toml_says_wins(swarm):  # noqa: F811
    (swarm.lab.folder / "swarm.toml").write_text('start = "make own"\n')
    begin(swarm)
    swarm.round("Make a shop", gives(part("cart"), start=START), does=builds())
    assert json.loads(swarm.work.proofs[0]["found"]["proof.json"])["start"] == "make own" and swarm.lab.runner.grader.started == [] and kept(swarm) is None


def test_the_picture_for_what_only_the_person_can_tell(swarm):  # noqa: F811
    begin(swarm)
    swarm.lab.runner.grader.shot = b"a picture"
    two = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it works"}, {"id": 2, "words": "Make", "proof": "look"}]
    d = swarm.round("Make a shop", gives(part("cart", requirements=[1, 2]), requirements=two, start=START), does=builds())
    one, look = d["card"]["requirements"]
    assert one["state"] == "proven" and look["state"] == "unproven" and [x["n"] for x in d["card"]["shots"]] == [2] and d["card"]["tag"] == "unproven"
    row = swarm.db.execute("SELECT digest FROM job_artifacts WHERE job_id = %s AND kind = 'shot'", (swarm.job,)).fetchone()
    assert swarm.lab.runner.objects.get(row["digest"]) == b"a picture"


# ---- nobody who builds sees one ----

def test_nothing_of_the_tests_gets_out(swarm):  # noqa: F811
    """In a round with a repair, and the round after it: all that an agent, the person's folder or the API gets."""
    begin(swarm, judge=lambda patch, tests, runs: dict.fromkeys(tests, (Run("passed") if b"good" in patch else Run("failed", said="SECRET-OUTPUT"),) * 3))
    d = swarm.round("Make a shop", gives(part("cart")), does=REPAIRED)
    job, seen, turns = UUID(swarm.job), list(swarm.work.seen), list(swarm.work.proofs)
    begin(swarm)
    swarm.round("Make a shop blue", gives(part("blue"), words="blue"), does={"Do the blue.": {"blue.py": "good\n"}})
    objects = swarm.lab.runner.objects
    digests = [r["digest"] for r in swarm.db.execute("SELECT DISTINCT digest FROM job_artifacts WHERE kind = 'proof'").fetchall()]
    hidden = ["SECRET", "test_moves"]
    assert digests and all(b"SECRET-TEST" in objects.get(x) for x in digests)

    def rows(sql):
        return {f"{sql[7:40]} {n}": str(r) for n, r in enumerate(swarm.db.execute(sql).fetchall())}
    agents = {f"prompt of {x['name']}": x["prompt"] for x in (*seen, *swarm.work.seen)}
    agents |= {f"writer {n}": x["prompt"] for n, x in enumerate(turns)}
    agents |= rows("SELECT told FROM tasks") | rows("SELECT * FROM findings") | rows("SELECT * FROM agents")
    agents |= {f"{r['kind']} {r['digest']}": objects.get(r["digest"]).decode() for r in swarm.db.execute("SELECT kind, digest FROM job_artifacts WHERE kind IN ('patch', 'handoff')").fetchall()}
    agents["what the orchestrator knows"] = str(store.swarm_view(swarm.db, UUID(swarm.job)))
    for where, text in agents.items():
        assert not [h for h in (*hidden, "SECRET-WORDS", *digests) if h in text], where

    files = {str(p): p.read_bytes().decode(errors="replace") for top in (swarm.lab.runner.config.home, swarm.lab.folder) for p in top.rglob("*")
             if p.is_file() and "objects" not in p.parts}
    api = {p: swarm.lab.client.get(p).text for p in (f"/jobs/{job}", "/jobs", "/world", f"/chats/{swarm.lab.id}")}
    # only the turn of who wrote them says what it did, to the person
    api["detail"] = json.dumps({**d, "attempts": [a for a in d["attempts"] if a["role"] != "proof"]})
    stored = rows("SELECT metrics FROM evidence") | rows("SELECT payload FROM receipts")
    assert len(files) > 3
    for where, text in {**files, **api, **stored}.items():
        assert not [h for h in hidden if h in text], where
    for digest in digests:
        assert swarm.lab.client.get(f"/jobs/{job}/patches/{digest}").status_code == 404


# ---- what stays open ----

def test_what_was_not_proven_stays_open_until_a_later_round_proves_it(swarm):  # noqa: F811
    two = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it works"}, {"id": 2, "words": "pretty", "proof": "look"}]
    begin(swarm, {})
    swarm.round("Make a shop, pretty", gives(part("cart", requirements=[1, 2]), requirements=two), does=builds())
    first = swarm.job
    assert [words for words, _ in swarm.now().unproven] == ["Make a shop", "pretty"] and swarm.now().unproven[0][1] == proof.LEFT_OUT
    begin(swarm)
    swarm.round("The other thing", gives(part("tax"), words="make a  SHOP"), does={"Do the tax.": {"tax.py": "good\n"}})             # the words of before
    assert [words for words, _ in swarm.now().unproven] == ["pretty"]
    one, look = swarm.db.execute("SELECT state, settled_by FROM requirements WHERE job_id = %s ORDER BY number", (first,)).fetchall()
    assert one["state"] == "proven" and one["settled_by"] is not None and (look["state"], look["settled_by"]) == ("unproven", None)
    # what only the person can tell is not repeated for ever
    for n in range(requirements.LOOK_ROUNDS):
        begin(swarm)
        swarm.round(f"More {n}", gives(part("tax"), words=f"More {n}"), does={"Do the tax.": {"tax.py": f"good {n}\n"}})
    assert swarm.now().unproven == ()


def test_the_newest_of_the_same_words_stays_open_and_starting_anew_ends_the_list(swarm):  # noqa: F811
    for n in range(2):
        begin(swarm, {})
        swarm.round("Make a shop", gives(part("cart")), does={"Do the cart.": {"x.py": f"good {n}\n"}})
    assert swarm.now().unproven == (("Make a shop", proof.LEFT_OUT),)
    begin(swarm)                            # a round that failed takes nothing off the list
    swarm.round("Make a shop", gives(part("cart")), does={"Do the cart.": {"y.py": "1\n"}}, outcome="rejected")
    assert swarm.now().unproven == (("Make a shop", proof.LEFT_OUT),)
    assert swarm.lab.client.post(f"/chats/{swarm.lab.id}/fresh").status_code == 200
    assert swarm.now().unproven == ()
