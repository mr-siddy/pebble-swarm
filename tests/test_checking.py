"""What follows once the parts of a round are over: code puts them together, somebody settles, finishes or repairs the whole,
and a checker looks at it. Whole rounds with the real runner, database and git; the agents' sessions are played."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from uuid import UUID

import pytest

from swarm import chats, checking, environment, faults, ledger, orchestrator, proof, store
from swarm.grader import Baseline
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_choosing import lab  # noqa: F401 - fixture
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


def test_what_nobody_settles_is_never_good(swarm):  # noqa: F811
    d = swarm.round("Make a shop", gives(part("one"), part("two")), does={**SAME, "settle each one": {"b": "b\n"}, "not accepted yet": {}, "It is not right yet": {"b": "c\n"}}, outcome=None)
    assert d["outcome"] in ("rejected", "no_candidate")
    seen = [e for e in d["evidence"] if e["verdict"] == "rejected:gate"]
    assert seen and "somebody has to choose, in same" in json.dumps(seen)


def test_three_that_build_on_each_other_and_one_of_them_left_nothing(swarm):  # noqa: F811
    plan = gives(part("back"), part("front", after=["back"]), part("text"))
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


@pytest.mark.parametrize("kinds,doubt", [(("passed",) * 3, False), (("failed", "passed", "failed"), True), (("error",) * 3, True), (("slow",) * 3, True)])
def test_a_test_that_shows_no_problem_stops_nothing(swarm, kinds, doubt):  # noqa: F811
    judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: kinds), finds({".proof/test_r1.py": ASKS}, risks=["No tax."]))
    d = swarm.round("Make a shop", gives(*TWO), does=MADE)
    assert d["card"]["tag"] == "proven" and swarm.who().count("Checker") == 1 and len(proof.of_round(swarm.db, UUID(swarm.job))) == 1
    assert d["card"]["risks"] == [*[checking.doubt("Make a shop")] * doubt, "No tax."]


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


def test_a_crash_at_any_place_of_a_merge_and_a_check_changes_nothing(swarm, monkeypatch):  # noqa: F811
    left, real, one = [0], faults.point, swarm.lab
    play, grader = one.runner.session_fn, one.runner.grader

    def point(name):
        left[0] -= 1
        if left[0] == 0:
            raise faults.FaultInjected(name)
        real(name)
    monkeypatch.setattr(faults, "point", point)
    seen = 0
    for nth in range(1, 150):
        judged(swarm, Judge(own=lambda patch: ("passed" if patch else "failed",) * 3, check=lambda patch: ("passed" if b"+tax" in patch else "failed",) * 3),
               *[finds({".proof/test_r1.py": ASKS}, risks=["No tax."])] * 6, tests=[OWN] * 4)
        play.route, play.seen, play.says = [gives(*TWO)] * 3, [], {}
        play.does = {"Do the cart.": {"a/cart.py": f"{nth}\n"}, "Do the page.": {"b/page.py": f"{nth}\n"}, "The parts of all agents are put together now": {"a/cart.py": f"tax {nth}\n"},
                     "Their work is put together": {"a/cart.py": f"tax {nth}\n"}}
        left[0] = 10_000
        job = swarm.job = one.say("Make a shop")
        left[0], crashed = nth, True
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
    assert 20 < seen < 149
