"""What follows once the parts of a round are over: code puts them together, somebody settles, finishes or repairs the whole,
and a checker looks at it. Whole rounds with the real runner, database and git; the agents' sessions are played."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import pytest

from swarm import chats, checking, environment, faults, ledger, metering, orchestrator, proof, store
from swarm.grader import Baseline
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_choosing import lab, says  # noqa: F401 - fixture
from tests.test_requirements import Tests, Work, gives, part, swarm  # noqa: F401 - fixture
from tests.test_runner import Clock, new_runner, run


def found(risks=(), wrong=(), before="I looked at it.") -> str:
    return f"{before}\n\n```check\n{json.dumps({'risks': list(risks), 'proof_wrong': list(wrong)})}\n```\n"


# ---- what it says ----

def test_reading_what_a_checker_says():
    said = found(["Slow with\n many carts.", "Slow with many carts.", " ", 3, *[f"r{n}" for n in range(20)]], [{"requirement": 2, "why": "It guesses\u202e a name."}, 4, "7"])
    got = checking.read(said)
    assert got.risks[:3] == ("Slow with many carts.", "r0", "r1") and len(got.risks) == checking.RISKS
    assert got.wrong == {2: "It guesses a name.", 4: "", 7: ""} and checking.words(said) == "I looked at it."
    assert len(checking.read(found(["x" * 5_000])).risks[0]) <= checking.RISK_CHARS + 1
    assert checking.read("```check\n{\"risks\": \"One.\"}\n```").risks == ("One.",)


@pytest.mark.parametrize("said", ["", "All is fine.", "```check\n{nope}\n```", "```check\n[1]\n```", '```json\n{"other": 1}\n```', "```check\n" + "[" * 100_000 + "\n```",
                                  found([], [{"requirement": True}, {"requirement": "all"}, {"why": "x"}, 0, 1.5, -1])])
def test_what_cannot_be_read_says_nothing(said):
    assert checking.read(said) == checking.Found()


# ---- putting parts together ----

class Builds(Tests):
    """The project's build writes `app/` from all that is in `web/`. `fails`: how often it does not work."""

    def __init__(self, fails=0):
        super().__init__(baseline=Baseline(1, None, generated=("app",)))
        self.fails, self.built = fails, []

    def baseline(self, task, mode, env=None):  # noqa: F811
        return self.base

    def rebuild(self, task, patch, folders, env):  # noqa: F811
        self.built.append((patch, tuple(folders)))
        if self.fails:
            self.fails -= 1
            return None, "error in web/b.ts: no such thing"
        parts = sorted(x[10:].decode() for x in patch.splitlines() if x.startswith(b"+++ b/web/"))
        return {"app/index.html": "+".join(parts).encode(), f"app/index-{len(parts)}.js": b"js", "app/index.js.map": b"map"}, ""


@pytest.fixture
def built(swarm):  # noqa: F811
    """A project with a frontend whose build is in git."""
    for path, text in {"app/index.html": "old", "app/index-0.js": "js", ".gitignore": "*.map\n"}.items():
        (swarm.lab.folder / path).parent.mkdir(exist_ok=True)
        (swarm.lab.folder / path).write_text(text)
    swarm.lab.runner.grader = Builds()
    env = environment.Env(environment.Recipe(checks=(environment.Check("build", ".", "build", "vite build"),)))
    swarm.lab.runner._env, swarm.lab.runner._clean_environments = lambda *a, **k: env, lambda: None
    return swarm


BOTH = [part("one", area=["web/one/**"]), part("two", area=["web/two/**"])]
MAKES = {"Do the one.": {"web/one/a.ts": "1\n", "app/index.html": "one", "app/index-one.js": "js"}, "Do the two.": {"web/two/b.ts": "2\n", "app/index.html": "two", "app/index-two.js": "js"}}
PLAIN = {".gitignore": "*.map\n", "app.py": "x = 1\n"}


def test_two_that_both_built_need_nobody_and_get_one_fresh_build(built):
    d = built.round("Make a shop", gives(*BOTH), does=MAKES, says={"Do the one.": "A cart.", "Do the two.": "A list."})
    assert sorted(built.who()) == ["Checker", "Flint", "Opal", "Orchestrator"] and built.merged["conflicts"] == [] and len(built.lab.runner.grader.built) == 1
    assert built.files(d) == {**PLAIN, "web/one/a.ts": "1\n", "web/two/b.ts": "2\n", "app/index.html": "one/a.ts+two/b.ts", "app/index-2.js": "js"}
    [row] = [a for a in d["attempts"] if a["role"] == "merge"]
    assert (row["kind"], row["name"], row["wave"], row["lane"]) == ("merge", "Put together", 2, orchestrator.JOIN)
    assert row["told"] == {"brief": "put the parts together", "joins": sorted(row["told"]["joins"], key=row["told"]["joins"].index)} and len(row["told"]["joins"]) == 2
    assert built.db.execute("SELECT hold_micros FROM attempts WHERE id = %s", (row["id"],)).fetchone()["hold_micros"] == 0
    # what the person reads is what both said
    assert chats.rounds(built.db, UUID(built.lab.id))[-1]["answer"] == "Flint: A cart.\n\nOpal: A list."


def test_a_build_that_fails_is_repaired_by_who_it_names(built):
    built.lab.runner.grader = Builds(fails=1)
    plan = gives(part("one", area=["web/a.ts"]), part("two", area=["web/b.ts"]))
    d = built.round("Make a shop", plan, does={"Do the one.": {"web/a.ts": "1\n"}, "Do the two.": {"web/b.ts": "2\n"}, "cannot be built": {"web/b.ts": "3\n", "app/index.html": "by hand"}})
    repair = next(x for x in built.work.seen if x["wave"] == 3)
    assert (repair["name"], repair["lane"], repair["resumed"]) == ("Opal", orchestrator.REPAIR, True)
    assert "> error in web/b.ts: no such thing" in repair["prompt"] and "`app`" in repair["prompt"] and "Never settle or change it by hand" in repair["prompt"]
    assert built.files(d)["web/b.ts"] == "3\n" and built.merged["rebuild"].startswith("error in") and d["card"]["risks"] == []


SAME = {"Do the one.": {"app.py": "x = 1\n", "same": "1\n", "a": "a\n"}, "Do the two.": {"same": "2\n"}}


def test_the_owner_of_a_file_settles_two_versions_of_it(swarm):  # noqa: F811
    d = swarm.round("Make a shop", gives(part("one"), part("two", area=["same"])), does={**SAME, "settle each one": {"same": lambda p: str(p.read_text().count("<<<<<<<")) + "\n"}})
    assert swarm.who() in (["Orchestrator", "Flint", "Opal", "Opal", "Checker"], ["Orchestrator", "Opal", "Flint", "Opal", "Checker"])
    settles = swarm.work.seen[3]
    assert "- same\n" in settles["prompt"] and "What each was to do:" in settles["prompt"] and settles["told"]["brief"] == "settle what does not fit together"
    assert swarm.files(d) == {"app.py": "x = 1\n", "same": "1\n", "a": "a\n"} and swarm.merged["conflicts"] == ["same"]


NOBODY = {"settle each one": {"b": "b\n"}, "not accepted yet": {}, "It is not right yet": {"b": "c\n"}}


def test_what_nobody_settles_is_never_good_but_there_is_something_to_look_at(swarm):  # noqa: F811
    two = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it works"}, {"id": 2, "words": "shop", "proof": "test", "expect": "it sells"}]
    d = swarm.round("Make a shop", gives(part("one"), part("two", requirements=[2]), part("three"), requirements=two),
                    does={**SAME, "Do the three.": {"c": "c\n"}, **NOBODY}, outcome="rejected")
    seen = [e for e in d["evidence"] if e["verdict"] == "rejected:gate"]
    assert seen and "somebody has to choose, in same" in json.dumps(seen)
    # the two that fit together, and it says what is missing
    assert swarm.files(d) == {"app.py": "x = 1\n", "same": "1\n", "a": "a\n", "c": "c\n"} and d["reason"] == "rejected:parts"
    card = d["card"]
    assert card["tag"] == "failed" and card["requirements"][1]["why"] == "the part for this does not fit to the rest, and is not in this result"
    assert card["known"] == 1 and "only a part of the work" in card["risks"][0] and "Do the two." in card["risks"][0] and "same" in card["risks"][0]
    assert store.swarm_view(swarm.db, UUID(swarm.job)) and swarm.now().changed == ()               # the project did not get it


def test_of_two_that_do_not_fit_one_is_left(swarm):  # noqa: F811
    d = swarm.round("Make a shop", gives(part("one"), part("two")), does={**SAME, **NOBODY}, outcome="rejected")
    assert swarm.files(d) == {"app.py": "x = 1\n", "same": "1\n", "a": "a\n"} and (d["reason"], d["card"]["tag"]) == ("rejected:parts", "failed")


def test_a_part_that_had_nothing_to_change_costs_no_turn_and_is_not_blamed(swarm):  # noqa: F811
    swarm.work.empty = {"Do the text."}
    d = swarm.round("Make a shop", gives(part("back"), part("text")), does={"Do the back.": {"a.py": "1\n"}})
    assert swarm.who().count("Opal") == 1 and d["card"]["requirements"][0]["why"] == proof.LEFT_OUT


def test_three_that_build_on_each_other_and_one_of_them_left_nothing(swarm):  # noqa: F811
    two = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it works"}, {"id": 2, "words": "shop", "proof": "test", "expect": "it sells"}]
    plan = gives(part("back"), part("front", after=["back"]), part("text", requirements=[2]), requirements=two)
    swarm.work.empty = {"Do the text."}
    d = swarm.round("Make a shop", plan, does={"Do the back.": {"app.py": "x = 2\n"}, "Do the front.": {"app.py": "x = 3\n"}, "The other parts are done": {}, "All the other parts are done": {"README.md": "Hi\n"}})
    [late] = [x for x in swarm.work.seen if x["wave"] == 3]
    assert (late["name"], late["lane"], late["resumed"]) == ("Jasper", orchestrator.FINISH + 2, True) and "changed no file" in late["prompt"]
    assert swarm.files(d) == {"app.py": "x = 3\n", "README.md": "Hi\n"} and swarm.who()[-1] == "Checker"
    assert d["card"]["requirements"][0]["why"] != "the part for this was not done"


def test_what_nobody_did_is_on_the_card(swarm):  # noqa: F811
    swarm.work.empty = {"Do the text."}
    d = swarm.round("Make a shop", gives({**part("back"), "requirements": []}, part("text")), does={"Do the back.": {"a.py": "1\n"}, "All the other parts are done": {}})
    assert [(r["state"], r["why"]) for r in d["card"]["requirements"]] == [("unproven", "the part for this was not done")] and d["card"]["tag"] == "unproven"
    assert swarm.files(d) == {"app.py": "x = 1\n", "a.py": "1\n"}


# ---- the checker ----

CHECKED = gives(part("cart"), check=True)


def test_it_changes_nothing_and_what_it_thinks_stops_nothing(swarm):  # noqa: F811
    swarm.work.checks = [(found(["It forgets the cart after a restart."], [{"requirement": 1, "why": "no"}], "All in all it is bad, throw it away."), {"app.py": "x = 0\n", "evil.py": "1\n"})]
    d = swarm.round("Make a shop", CHECKED, does={"Do the cart.": {"cart.py": "1\n"}})
    assert swarm.files(d) == {"app.py": "x = 1\n", "cart.py": "1\n"} and swarm.who() == ["Orchestrator", "Flint", "Checker"]
    looks = swarm.work.seen[-1]
    assert looks["parent"].count(b"+++ b/") == 1 and looks["agent_id"] is None and '1. "Make a shop" It is met when: it works' in looks["prompt"]
    assert "in euros" in looks["prompt"] and "cart: add(id)" in looks["prompt"] and "Done." not in looks["prompt"]
    [row] = [a for a in d["attempts"] if a["role"] == "check"]
    assert row["patch_digest"] is None and row["summary"] == "All in all it is bad, throw it away." and row["source"].startswith("codex")      # another kind than its maker
    assert d["card"]["risks"] == ["It forgets the cart after a restart."] and len(swarm.lab.agents()) == 2
    # it has seen no hidden test, so it cannot say that one is wrong
    assert "proof_wrong" not in swarm.db.execute("SELECT result FROM attempts WHERE id = %s", (row["id"],)).fetchone()["result"]


def test_one_that_says_nothing_readable_has_checked(swarm):  # noqa: F811
    swarm.work.checks = [("```check\n{oh\n```", {})]
    d = swarm.round("Make a shop", CHECKED)
    assert d["card"]["risks"] == [] and swarm.who().count("Checker") == 1


# ---- a crash ----

@pytest.mark.parametrize("point,role", [("dispatch_commit", "merge"), ("merge", "merge"), ("dispatch_commit", "check"), ("container_start", "check"), ("artifacts", "check")])
def test_a_crash_while_it_is_put_together_or_checked_changes_nothing(swarm, home, monkeypatch, point, role):  # noqa: F811
    from swarm import faults
    swarm.work.route, swarm.work.checks = [gives(part("one"), part("two"))], [(found(["One."]), {"x": "1"}), (found(["One."]), {"x": "1"})]
    swarm.work.does = {"Do the one.": {"a": "1\n"}, "Do the two.": {"b": "2\n"}}
    job, runner, crashed = swarm.lab.say("Make a shop"), swarm.lab.runner, []

    def at(name):
        now = swarm.db.execute("SELECT t.role FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.state = 'running' ORDER BY a.created_at DESC LIMIT 1").fetchone()
        if name == point and not crashed and now and now["role"] == role:
            crashed.append(name)
            raise faults.FaultInjected(name)
    monkeypatch.setattr(faults, "point", at)
    for _ in range(3_000):
        if store.job_row(swarm.db, UUID(job))["state"] == "closed":
            break
        try:
            if not runner.step():
                runner._wake.wait(0.05)
                runner._wake.clear()
        except faults.FaultInjected:
            runner.close()
            runner = new_runner(home, swarm.lab.runner.clock, Tests(), swarm.work, max_parallel=50)
            runner.recover()
    d = swarm.lab.client.get(f"/jobs/{job}/detail").json()
    swarm.job = job
    assert crashed and d["outcome"] == "accepted" and d["card"]["risks"] == ["One."] and ledger.check_invariants(swarm.db, UUID(job), settled=True) == []
    assert swarm.files(d) == {"app.py": "x = 1\n", "a": "1\n", "b": "2\n"}
    assert [a["state"] for a in d["attempts"] if a["role"] == role] == ["lost", "succeeded"]
    runner.close()


# ---- its tests, as code runs them ----

ASKS = "SECRET-CHECK def test_tax(call): assert call('cart:tax') == 1"


def finds(files=None, says="I tried it.", risks=(), wrong=()):
    """What a checker leaves."""
    return found(risks, [{"requirement": n, "why": "it guesses"} for n in wrong], says), files or {}


class Judge:
    """What tests find, by their text: `rules[text](patch)`."""

    def __init__(self, **rules) -> None:
        self.rules, self.calls = rules, []

    def __call__(self, patch, tests, runs):
        self.calls.append((bool(patch), sorted(tests), runs))
        return {n: self.rules[t.decode().split()[0].removeprefix("SECRET-").lower()](patch) for n, t in tests.items()}


def always(kind):
    return lambda patch: (kind,) * 3


OWN = {"test_r1.py": "SECRET-OWN"}
TWO = (part("cart", area=["a/**"]), part("page", area=["b/**"]))
MADE = {"Do the cart.": {"a/cart.py": "1\n"}, "Do the page.": {"b/page.py": "2\n"}}


def judged(swarm, judge, *checks, tests=(OWN,)):  # noqa: F811
    swarm.work.tests, swarm.work.proofs, swarm.work.checks = list(tests), [], list(checks)
    swarm.lab.runner.grader.proofs = judge
    return judge


def test_a_failing_test_of_the_checker_sends_the_work_back(swarm):  # noqa: F811
    judge = judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3),
                   finds({".proof/test_r1.py": ASKS, "b/evil.py": "1\n"}))
    d = swarm.round("Make a shop", gives(*TWO), does={**MADE, "The parts of all agents are put together now": {"a/cart.py": "tax\n"}})
    who = swarm.who()
    assert who[0] == "Orchestrator" and who[3:] == ["Checker", who[4], "Checker"] and who[4] in ("Flint", "Opal")
    again = swarm.work.seen[4]["prompt"]
    assert "Requirement 1 is not met: it works" in again and "SECRET" not in again and "test_r1" not in again and "I tried it" not in again
    assert d["card"]["tag"] == "proven" and swarm.files(d)["a/cart.py"] == "tax\n" and "b/evil.py" not in swarm.files(d)
    assert (True, [1], 3) in judge.calls and len(proof.of_round(swarm.db, UUID(swarm.job))) == 2       # both count at the end


def test_what_the_checker_shows_and_nobody_repairs_is_a_failure(swarm):  # noqa: F811
    judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=always("failed")), finds({".proof/test_r1.py": ASKS}))
    d = swarm.round("Make a shop", gives(*TWO), does=MADE, outcome="rejected")
    assert (d["reason"], d["card"]["tag"], swarm.wishes[0]["why"]) == ("rejected:proof", "failed", "it works") and d["frozen_digest"]
    assert "SECRET" not in json.dumps([d["card"], d["evidence"]])


@pytest.mark.parametrize("kinds,doubt", [(("passed",) * 3, False), (("failed", "passed", "failed"), True), (("error",) * 3, True), (("slow",) * 3, True),
                                         (("unable",) * 3, True), (("failed", "failed", "unable"), True)])
def test_a_test_that_shows_no_problem_stops_nothing(swarm, kinds, doubt):  # noqa: F811
    judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: kinds), finds({".proof/test_r1.py": ASKS}, risks=["No tax."]))
    d = swarm.round("Make a shop", gives(*TWO), does=MADE)
    assert d["card"]["tag"] == "proven" and swarm.who().count("Checker") == 1 and len(proof.of_round(swarm.db, UUID(swarm.job))) == 1
    assert d["card"]["risks"] == [*[checking.doubt("Make a shop")] * doubt, "No tax."]


PAGE = "SECRET-PAGE def test_tax(app): assert get(app)"


def started(swarm, *works):  # noqa: F811
    """The project has an older way to be started, and the plan gives another. `works(command, patch)`"""
    environment.keep_start(swarm.db, UUID(swarm.lab.id), environment.Start("make old", "http://localhost:1"))
    grader, prove, tried = swarm.lab.runner.grader, swarm.lab.runner.grader.prove, []
    grader.starts = lambda task, patch, start, env=None: {"command": start.command, "url": start.url, "started": works[0](start.command, patch), "tail": ""}

    def noted(task, patch, tests, wanted, env=None, **kw):  # noqa: F811
        tried.append((env.recipe.start.command, PAGE.encode() in tests))
        return prove(task, patch, tests, wanted, env, **kw)
    grader.prove = noted
    return tried


RUNS_AT = {"command": "make run", "url": "http://localhost:1"}


def test_something_that_no_longer_works_is_a_failure_if_the_checker_shows_it_on_the_running_project(swarm):  # noqa: F811
    judged(swarm, Judge(own=always("passed"), page=always("failed")), finds({".proof/test_r1.py": PAGE}))
    d = swarm.round("Make a shop", gives(*TWO, requirements=[{"id": 1, "words": "Make a shop", "proof": "keeps", "expect": "it works"}], start=RUNS_AT), does=MADE,
                    outcome="rejected")
    assert (d["reason"], d["card"]["tag"]) == ("rejected:proof", "failed")


def test_a_problem_that_was_seen_with_one_start_is_not_gone_with_another(swarm):  # noqa: F811
    """The first result can be started in the old way, the repaired one only as the plan says."""
    judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, page=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3),
           finds({".proof/test_r1.py": PAGE}))
    swarm.round("What is it?", says(do="answer"), outcome="no_candidate")
    tried = started(swarm, lambda command, patch: command == "make run" or b"+tax" not in patch)
    d = swarm.round("Make a shop", gives(*TWO, start=RUNS_AT), does={**MADE, "The parts of all agents are put together now": {"a/cart.py": "tax\n"}})
    assert {("make old", True), ("make run", True)} <= set(tried) and d["card"]["tag"] == "unproven"


def test_a_problem_that_was_seen_on_the_running_project_can_be_repaired(swarm):  # noqa: F811
    """What the checker's test shows then counts, although the writer had no test."""
    judged(swarm, Judge(page=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3), finds({".proof/test_r1.py": PAGE}), tests=(None, None, None))
    d = swarm.round("Make a shop", gives(*TWO, start=RUNS_AT), does={**MADE, "The parts of all agents are put together now": {"a/cart.py": "tax\n"}})
    assert d["card"]["tag"] == "proven"


def test_a_test_with_a_name_that_nobody_agreed_on_shows_nothing():
    fails = proof.ProofRun({1: (proof.Run("failed", ("basket",)),) * 3, 2: (proof.Run("failed", ("cart",)),) * 3, 3: (proof.Run("passed"),) * 3, 4: (proof.Run("failed"),)})
    assert proof.shown(fails, "a cart") == ({2}, {1, 4})


def test_a_proof_that_failed_twice_is_judged(swarm):  # noqa: F811
    """Only then a checker sees it, and it can only take it away."""
    judged(swarm, Judge(own=always("failed")), finds(wrong=[1]))
    d = swarm.round("Make a shop", gives(*TWO), does=MADE | {"The parts of all agents are put together now": {"a/cart.py": "3\n"}})
    [check] = [x for x in swarm.work.seen if x["name"] == "Checker"]
    assert check["found"]["hidden_r1.py"] == b"SECRET-OWN" and "`.proof/hidden_r1*.py`" in check["prompt"] and "conftest.py" in check["found"]
    assert (d["outcome"], d["card"]["tag"], swarm.wishes[0]["why"]) == ("accepted", "unproven", proof.WITHDRAWN)
    assert not any("SECRET" in x["prompt"] for x in swarm.work.seen)


def test_right_work_is_not_lost_because_its_maker_changes_nothing(swarm):  # noqa: F811
    judged(swarm, Judge(own=always("failed")), finds(wrong=[1]))
    d = swarm.round("Make a shop", gives(part("cart")), does={"Do the cart.": {"cart.py": "1\n"}, "Your result was tested": {}})
    assert swarm.who() == ["Orchestrator", "Flint", "Flint", "Checker"] and swarm.wishes[0]["why"] == proof.WITHDRAWN


@pytest.mark.parametrize("role", ["check", "tests"])
def test_finished_work_waits_only_a_while_for_an_extra(swarm, home, role):  # noqa: F811
    """All logins reach their limit once the parts are put together; or the only one is in use elsewhere when the tests are to be written."""
    one, (work, again) = swarm.lab, (("merge", "check") if role == "check" else ("work", "proof"))
    play = one.runner.session_fn
    play.route, play.seen, play.does, play.says = [gives(*(TWO if role == "check" else [part("cart")]))], [], MADE, {}
    job, began, at_once = swarm.lab.say("Make a shop"), None, one.runner._sessions_by_source
    if role == "tests":
        names = [s["name"] for s in swarm.db.execute("SELECT name FROM sources").fetchall()]
        swarm.db.execute("UPDATE sources SET max_parallel = 1")
        one.runner._source_for, usual = (lambda job, view, order, *a: None if order.role in ("proof", "check") else usual(job, view, order, *a)), one.runner._source_for
        assert names
    restarted = False
    for _ in range(6000):
        moved = one.runner.step()
        if store.job_row(swarm.db, UUID(job))["state"] != "open":
            break
        if began is None and swarm.db.execute("SELECT 1 FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s AND t.role = %s AND a.state = 'succeeded'", (job, work)).fetchone():
            began = one.runner.clock()
            if role == "check":
                for r in swarm.db.execute("SELECT name, agent FROM sources").fetchall():
                    metering.record_throttle(swarm.db, f"subscription:{r['agent']}" + (f":{r['name']}" if r["name"] != r["agent"] else ""), began + timedelta(hours=9), None)
        if not moved:
            one.runner._wake.wait(0.02)
            one.runner._wake.clear()
            if began and not one.runner._checks and not one.runner._sessions:
                one.runner.clock.advance(60)
                if role == "check" and not restarted and one.runner.clock() - began > timedelta(minutes=5):          # a restart does not begin anew
                    one.runner.close()
                    one.runner, restarted = new_runner(home, Clock(one.runner.clock()), one.runner.grader, play), True
                    one.runner.recover()
    waited = one.runner.clock() - began
    run(swarm.db, one.runner, job, max_steps=2000)
    d = one.client.get(f"/jobs/{job}/detail").json()
    assert d["outcome"] == "accepted" and timedelta(minutes=9) < waited < timedelta(minutes=14 if role == "check" else 26), waited
    assert not [a for a in d["attempts"] if a["role"] == again] and "Nobody checked the whole result: no agent was free for it." in d["card"]["risks"]
    assert role == "check" or d["card"]["requirements"][0]["why"] == proof.NO_AGENT


def test_a_withdrawal_cancels_only_what_was_there_before_it(swarm):  # noqa: F811
    """The hidden test guesses a name, and the work is wrong, too: the checker says both, and code sees its test fail."""
    judged(swarm, Judge(own=always("failed"), check=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3), finds({".proof/test_r1.py": ASKS}, wrong=[1]))
    does = {"Do the cart.": {"cart.py": "1\n"}, "Your result was tested": {"cart.py": "2\n"}}
    d = swarm.round("Make a shop", gives(part("cart")), does=does, outcome="rejected")
    assert (d["reason"], d["card"]["tag"], swarm.wishes[0]["why"]) == ("rejected:proof", "failed", "it works")
    # and what is put right after that is proven: by a test that code has seen fail
    judged(swarm, Judge(own=always("failed"), check=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3), finds({".proof/test_r1.py": ASKS}, wrong=[1]))
    d = swarm.round("Make a shop", gives(part("cart")), does=does | {"What was tried before": {"cart.py": "tax\n"}})
    assert d["card"]["tag"] == "proven" and swarm.files(d)["cart.py"] == "tax\n"


BOTH_WISHES = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it works"}, {"id": 2, "words": "shop", "proof": "test", "expect": "tax"}]


def test_an_older_result_is_judged_again_once_a_proof_is_taken_back(swarm):  # noqa: F811
    """The first result is right and the test for 1 is wrong. The checker says so, and shows what the repair broke."""
    judged(swarm, Judge(one=always("failed"), two=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: ("failed" if b"+broke" in patch else "passed",) * 3),
           finds({".proof/test_r2.py": ASKS}, wrong=[1]), tests=[{"test_r1.py": "SECRET-ONE", "test_r2.py": "SECRET-TWO"}])
    d = swarm.round("Make a shop", gives(part("cart", requirements=[1, 2]), requirements=BOTH_WISHES),
                    does={"Do the cart.": {"cart.py": "good\n"}, "Your result was tested": {"cart.py": "broke\n"}, "What was tried before": {"cart.py": "WRONG\n"}})
    assert swarm.files(d)["cart.py"] == "good\n" and [(r["state"], r["why"]) for r in d["card"]["requirements"]] == [("unproven", proof.WITHDRAWN), ("proven", "")]


def test_no_verdict_rests_on_a_proof_that_was_taken_back(swarm):  # noqa: F811
    """The time ends with the turn of the checker: nothing can be judged again before the final check."""
    runner, over = swarm.lab.runner, []
    step = runner._step_open

    def late(job, *a):
        if not over and swarm.db.execute("SELECT 1 FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE t.role = 'check' AND a.state = 'succeeded'").fetchone():
            over.append(1)
            runner.clock.advance((job["deadline"] - runner.clock()).total_seconds() - 100)
        return step(job, *a)
    runner._step_open = late
    judged(swarm, Judge(own=always("failed")), finds(wrong=[1]))
    d = swarm.round("Make a shop", gives(part("cart")), does={"Do the cart.": {"cart.py": "1\n"}, "Your result was tested": {"cart.py": "2\n"}})
    assert over and swarm.wishes[0]["why"] == proof.WITHDRAWN and d["card"]["tag"] == "unproven"


def test_a_checker_that_was_shown_no_proof_takes_none_away(swarm):  # noqa: F811
    judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3), finds(wrong=[1]))
    d = swarm.round("Make a shop", gives(*TWO), does=MADE)
    [check] = [x for x in swarm.work.seen if x["name"] == "Checker"]
    assert d["card"]["tag"] == "proven" and sorted(check["found"]) == ["conftest.py", "proof.json"]


def test_tests_that_cannot_be_run_are_a_risk(swarm):  # noqa: F811
    def breaks(patch):
        raise RuntimeError("no Docker")
    judge = judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=breaks), finds({".proof/test_r1.py": ASKS}))
    d = swarm.round("Make a shop", gives(*TWO), does=MADE)
    assert d["card"]["risks"] == [checking.NOT_RUN] and d["card"]["tag"] == "proven" and judge.calls.count((True, [1], 3)) == 3


def test_the_final_check_does_not_wait_for_a_check_that_no_longer_counts(swarm):  # noqa: F811
    """The tests of a checker take too long, and there is only one place for checks."""
    one, gate = swarm.lab, threading.Event()
    judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=always("failed")), finds({".proof/test_r1.py": ASKS}))
    one.runner.config = replace(one.runner.config, check_workers=1)
    prove, held = one.runner.grader.prove, []

    def slow(task, patch, tests, *a, **kw):  # noqa: F811
        if ASKS.encode() in tests:
            held.append(1)
            assert gate.wait(60)
        return prove(task, patch, tests, *a, **kw)
    one.runner.grader.prove = slow
    play = one.runner.session_fn
    play.route, play.seen, play.does, play.says = [gives(*TWO)], [], MADE, {}
    job = one.say("Make a shop")
    for _ in range(6000):
        one.runner.step()
        if held:
            break
    row = store.job_row(swarm.db, UUID(job))
    assert held and row["state"] == "open"
    one.runner.clock.advance((row["deadline"] - one.runner.clock()).total_seconds() - 60)
    run(swarm.db, one.runner, job, max_steps=2000)
    d = one.client.get(f"/jobs/{job}/detail").json()
    gate.set()
    assert (d["outcome"], d["card"]["tag"], d["card"]["risks"]) == ("accepted", "proven", [checking.LATE]) and one.runner.errors == []


@pytest.mark.parametrize("first", range(1, 5))
def test_a_crash_at_any_place_after_the_parts_changes_nothing(swarm, monkeypatch, first):  # noqa: F811
    """From the merge on; before that: tests/test_proof_rounds.py. In four pieces, because each round takes seconds."""
    left, whole, real, one = [0], [False], faults.point, swarm.lab
    play, grader = one.runner.session_fn, one.runner.grader

    def point(name):
        whole[0] |= name == "merge"
        left[0] -= whole[0]
        if whole[0] and left[0] == 0:
            raise faults.FaultInjected(name)
        real(name)
    monkeypatch.setattr(faults, "point", point)
    seen = 0
    for nth in range(first, 150, 4):
        judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3),
               *[finds({".proof/test_r1.py": ASKS}, risks=["No tax."])] * 6, tests=[OWN] * 4)
        play.route, play.seen, play.says = [gives(*TWO)] * 3, [], {}
        play.does = {"Do the cart.": {"a/cart.py": f"{nth}\n"}, "Do the page.": {"b/page.py": f"{nth}\n"}, "The parts of all agents are put together now": {"a/cart.py": f"tax {nth}\n"},
                     "Their work is put together": {"a/cart.py": f"tax {nth}\n"}}
        left[0] = 10_000
        job = swarm.job = one.say("Make a shop")
        left[0], whole[0], crashed = nth, False, True
        try:
            run(swarm.db, one.runner, job, max_steps=3000)
            crashed = left[0] <= 0
        except faults.FaultInjected:
            pass
        left[0] = 10_000
        if crashed:
            one.runner.close()
            one.runner = new_runner(one.runner.config.home, Clock(one.runner.clock()), grader, play)
            one.runner.recover()
            run(swarm.db, one.runner, job, max_steps=3000)
        d = one.client.get(f"/jobs/{job}/detail").json()
        assert (d["outcome"], (d["card"] or {}).get("tag")) == ("accepted", "proven"), (nth, crashed, d["state"], d["reason"], d["attempts"], one.runner.errors)
        files = swarm.files(d)
        assert (files["a/cart.py"], files["b/page.py"]) == (f"tax {nth}\n", f"{nth}\n"), nth
        assert ledger.check_invariants(swarm.db, UUID(job), settled=True) == []
        seen += crashed
        if not crashed:
            break
    assert 4 < seen < 30


@pytest.mark.parametrize("when", ["parts", "merge", "check"])
def test_a_new_baseline_holds_up_nothing(built, when):
    """The packages can be installed from some moment of the round on, and there is one place for checks."""
    runner, env = built.lab.runner, built.lab.runner._env()
    runner.config = replace(runner.config, check_workers=1)
    made = []

    class Late(Builds):
        def baseline(self, task, mode, env=None):  # noqa: F811
            made.append(env.ok)
            return self.base
    runner.grader = grader = Late()
    judge = judged(built, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3),
                   finds({".proof/test_r1.py": ASKS}))

    def now(*_a, **_kw):
        there = made and {"parts": True, "merge": bool(grader.built), "check": any(patch and runs for patch, _, runs in judge.calls)}[when]
        return replace(env, key="k", ok=bool(there), failed=not there)
    runner._env = now
    d = built.round("Make a shop", gives(*BOTH), does={**MAKES, "The parts of all agents are put together now": {"web/one/a.ts": "tax\n"}})
    assert made[0] is False and made[1:] and all(made[1:]) and store.baseline(built.db, UUID(built.job)).detail["environment"]["ok"]
    assert built.who()[3:].count("Checker") == 2 and d["card"]["tag"] == "proven" and built.files(d)["web/one/a.ts"] == "tax\n"
