"""swarm.orchestrator: who does what in a round of a project's swarm (pure)."""
from __future__ import annotations

import json
import os
import random
from dataclasses import replace
from datetime import timedelta

import pytest

from swarm import strategies
from swarm.crew import Want, kinds
from swarm.orchestrator import CHECK, FINISH, JOIN, ORCHESTRATED, REPAIR, held, open_ends, proofs, read, whole, with_conflicts, without_plan
from swarm.strategies import decide, default_max_sessions
from swarm.sources import build
from swarm.views import AgentView, BaselineRecord, Freeze, Merge, ProofView, RoundView, RunningSession, Stop, SwarmView, Wait, WorkOrder
from tests.test_strategy import INC, NOW, PASS, RCOR, RGATE, USD, sess, uid, view

BOSS, FLINT, OPAL = AgentView(uid(70), "Orchestrator", "claude", True), AgentView(uid(71), "Flint", "claude", True), AgentView(uid(72), "Opal", "codex", True)


def block(**plan) -> str:
    return "Some words.\n\n```swarm\n" + json.dumps(plan) + "\n```\n"


ANSWER = block(do="answer")


def work(*agents, check=False) -> str:
    return block(do="work", agents=[{"name": n, "task": t} for n, t in agents], check=check)


def route(said, n=1, **kw):
    return replace(sess(n, None, patch=False, **kw), role="route", said=said, agent=BOSS.id)


def s(n, verdict=PASS, *, lane=0, wave=1, agent=None, said="", source="a", **kw):
    return replace(sess(n, verdict, **kw), lane=lane, wave=wave, agent=agent, said=said, source=source)


def v(*sessions, running=(), swarm=None, **kw):
    kw.setdefault("deadline", NOW + timedelta(hours=1))
    kw.setdefault("writer", "blocked")           # no hidden tests: tests/test_proof.py
    kw.setdefault("max_sessions", default_max_sessions(ORCHESTRATED, 4))
    return view(*sessions, strategy=ORCHESTRATED, running=tuple(running), running_attempts=len(running),
                swarm=swarm or SwarmView("Make a shop", None, BOSS, (FLINT, OPAL)), **kw)


def merged(n, verdict=PASS, *, wave=2, conflicts=(), rebuild="", **kw):
    return replace(s(n, verdict, lane=JOIN, wave=wave, source=None, **kw), role="merge", conflicts=tuple(conflicts), rebuild=rebuild)


def check(n, of, *, wave=3, **kw):
    return replace(s(n, None, patch=False, lane=CHECK, wave=wave, parent=of, **kw), role="check")


def changed(record, *paths, **proof):
    """With the files of its patch, and what the hidden tests say: r1="failed"."""
    metrics = {"gate": {"changes": [{"status": "M", "path": p, "mode": "100644"} for p in paths]}}
    if proof:
        metrics["proof"] = {"requirements": {k[1:]: {"state": x, "why": "a page" if x == "failed" else ""} for k, x in proof.items()}}
    return replace(record, screen_metrics={**record.screen_metrics, **metrics})


# ---- the plan ----

def test_reading_the_plan():
    team = (FLINT, OPAL)
    assert read(ANSWER, team).do == "answer" and without_plan(ANSWER) == "Some words."
    plan = read(work(("flint ", "a"), ("new", "b"), check=True), team)
    assert [(p.task, p.agent) for p in plan.parts] == [("a", FLINT), ("b", None)] and plan.check
    assert read(block(do="compete", task="x"), team).parts[0].task == "x"
    # one agent has one task; a name nobody has is a new agent
    assert [p.agent for p in read(work(("Flint", "a"), ("Flint", "b"), ("Zed", "c")), team).parts] == [FLINT, None, None]


@pytest.mark.parametrize("said", ["", "I would do it", "```swarm\n{nope}\n```", '```swarm\n{"do": "answer"}\n```', "```swarm\n[1]\n```",
                                  block(do="fly"), block(do="work", agents=[]), block(do="work", agents=["Flint"]), block(do="compete"),
                                  work(("Flint", " "))])
def test_what_is_no_plan(said):
    assert read(said, ()) is None


def test_the_last_block_counts_and_code_is_left_alone():
    said = '```json\n{"a": 1}\n```\n' + ANSWER + "\nNo:\n\n" + work(("new", "x"))
    assert read(said, ()).do == "work" and '{"a": 1}' in without_plan(said)
    ran = "Start it so.\n```run\npython3 app.py\n```\n\n```swarm\n{\"do\": \"answer\"}\n```"
    assert without_plan(ran) == "Start it so.\n```run\npython3 app.py\n```"
    assert without_plan('```json\n{"a": 1}\n```') == '```json\n{"a": 1}\n```'


# ---- routing ----

def test_the_orchestrator_starts_at_once_and_everybody_else_after_it():
    d = decide(v(baseline=None))
    assert isinstance(d, WorkOrder) and (d.role, d.agent, d.handoff) == ("route", BOSS.id, "") and d.session_timeout_s == 600
    assert "Make a shop" in d.prompt and "Flint (claude)" in d.prompt and '"do": "work"' in d.prompt
    assert "Make a shop" in d.again and len(d.again) < len(d.prompt)
    assert decide(v(running=[RunningSession("route")])) == Wait()
    assert decide(v(route(work(("new", "x"))), baseline=None)) == Wait()        # the project's tests are not measured yet
    assert decide(v(swarm=SwarmView("Hi"))).agent is None                       # the first message makes it


def test_an_answer_ends_the_round():
    assert decide(v(route(ANSWER))) == Stop("answered") == decide(v(route(ANSWER), baseline=None))
    assert decide(v(route(ANSWER), cancel_requested=True)) == Stop("cancelled")


def test_one_agent_goes_on_or_a_new_one_starts():
    d = decide(v(route(work(("Flint", "Add tax")))))
    assert (d.role, d.agent, d.wave, d.lane, d.brief, d.task) == ("work", FLINT.id, 1, 0, "Add tax", "Add tax")
    assert "Add tax" in d.again and "Make a shop" in d.again and "Add tax" in d.prompt
    assert decide(v(route(work(("new", "Add tax"))))).agent is None


@pytest.mark.parametrize("turns", [[route("no plan here")], [route("", 1, lost=True), route("", 2, lost=True)],
                                   [route("", 1, ended_by="crashed"), route("", 2, ended_by="timeout")]])
def test_without_a_plan_one_agent_gets_the_message_as_it_is(turns):
    d = decide(v(*turns))
    assert (d.role, d.agent, d.task) == ("work", None, "Make a shop") and "The person asks you:\n\nMake a shop" in d.prompt


def test_a_lost_orchestrator_tries_once_more():
    assert decide(v(route("", 1, lost=True))).role == "route"


def test_a_message_to_an_agent_goes_straight_to_it():
    d = decide(v(swarm=SwarmView("Use tabs", OPAL, BOSS, (FLINT, OPAL))))
    assert (d.role, d.agent, d.task) == ("work", OPAL.id, "") and "The person writes to you:\n\nUse tabs" in d.again


# ---- one agent ----

ONE = route(work(("Flint", "x")))
CHECKED = route(work(("Flint", "x"), check=True))


def test_what_passes_is_the_result():
    assert decide(v(ONE, s(2))) == Freeze("p2")
    assert decide(v(ONE, s(2, INC))) == Freeze("p2")


def test_a_failure_goes_back_to_its_maker_twice():
    d = decide(v(ONE, s(2, RCOR, agent=FLINT.id)))
    assert (d.parent_digest, d.agent, d.wave, d.lane) == ("p2", FLINT.id, 2, REPAIR) and "not accepted yet" in d.again
    d = decide(v(ONE, s(2, RCOR, agent=FLINT.id), s(3, RCOR, wave=2, agent=FLINT.id)))
    assert (d.parent_digest, d.wave) == ("p3", 3)
    end = decide(v(ONE, s(2, RCOR), s(3, RCOR, wave=2), s(4, RGATE, wave=3)))
    assert isinstance(end, (Freeze, Stop))
    assert decide(v(ONE, s(2, RCOR), s(3, PASS, wave=2))) == Freeze("p3")


def test_an_answer_from_an_agent_is_one_and_a_crash_is_not():
    assert decide(v(ONE, s(2, None, patch=False))) == Stop("answered")
    assert decide(v(ONE, s(2, None, patch=False, ended_by="crashed"))) == Stop("no_candidate")
    assert decide(v(ONE, s(2, None, patch=False, lost=True))).wave == 1
    assert decide(v(ONE, s(2, None, patch=False, lost=True), s(3, None, patch=False, lost=True))) == Stop("no_candidate")


def test_a_checker_looks_at_it_if_the_orchestrator_wants_it():
    d = decide(v(CHECKED, s(2, said="Made it.", agent=FLINT.id)))
    assert (d.role, d.lane, d.wave, d.parent_digest, d.other_than, d.agent, d.log) == ("check", CHECK, 2, "p2", "a", None, "")
    assert "Make a shop" in d.prompt and "Made it." not in d.prompt and ".proof/test_r1.py" in d.prompt and '"proof_wrong": []' in d.prompt
    assert decide(v(CHECKED, s(2), check(3, "p2", wave=2))) == Freeze("p2")
    assert decide(v(CHECKED, s(2), check(3, "p2", wave=2, lost=True))).role == "check"                     # once more, ...
    assert decide(v(CHECKED, s(2), check(3, "p2", wave=2, lost=True), check(4, "p2", lost=True))) == Freeze("p2")      # ... and then without
    # its test failed: the runner says so in the screen of the result, and then that has failed like any other
    d = decide(v(CHECKED, changed(s(2, "rejected:proof", agent=FLINT.id), "a.py", r1="failed"), check(3, "p2", wave=2)))
    assert (d.lane, d.parent_digest, d.agent) == (REPAIR, "p2", FLINT.id)
    d = decide(v(CHECKED, s(2, RCOR), check(3, "p2", wave=2), s(4, wave=3)))                               # what is new is looked at, too
    assert (d.role, d.parent_digest) == ("check", "p4")
    assert decide(v(CHECKED, s(2, RCOR), check(3, "p2", wave=2), s(4, wave=3), check(5, "p4", wave=4))) == Freeze("p4")


# ---- several ----

THREE = route(work(("Flint", "one"), ("Opal", "two"), ("new", "three")))


def test_parts_are_done_at_the_same_time_and_put_together():
    orders, running = [], []
    while isinstance(d := decide(v(THREE, running=running)), WorkOrder):
        orders.append(d)
        running.append(RunningSession("work", d.lane, d.wave))
    assert d == Wait() and [(o.lane, o.agent, o.task) for o in orders] == [(0, FLINT.id, "one"), (1, OPAL.id, "two"), (2, None, "three")]
    assert sum(o.hold_micros for o in orders) <= 5 * USD and "- Opal: two" in orders[0].prompt and ": one\n" not in orders[0].prompt
    done = [s(2, lane=0, said="A"), s(3, RCOR, lane=1, said="B")]
    assert decide(v(THREE, *done, running=[RunningSession("work", 2, 1)])) == Wait()
    d = decide(v(THREE, *done, s(4, None, patch=False, lane=2, said="Nothing to do"), swarm=TWO))
    assert d == Merge(("p2", "p3"), 2, JOIN, (None, None), "Flint: A\n\nOpal: B\n\nJasper: Nothing to do")
    assert "- a.py\n" in with_conflicts("x {conflicts}", ["a.py"]) and with_conflicts("x {conflicts}", []) == "x "


PARTS = [s(2, lane=0, agent=FLINT.id, said="A"), s(3, lane=1, agent=OPAL.id, said="B"), s(4, lane=2, agent=uid(80), said="C")]


def test_the_whole_is_the_result_and_never_a_part():
    assert decide(v(THREE, *PARTS, merged(5))).role == "check"
    assert decide(v(THREE, *PARTS, merged(5), check(6, "p5"))) == Freeze("p5")
    assert decide(v(THREE, *PARTS, running=[RunningSession("merge", JOIN, 2)])) == Wait()
    again = decide(v(THREE, *PARTS, merged(5, None, patch=False, lost=True)))
    assert isinstance(again, Merge) and (again.patches, again.wave) == (("p2", "p3", "p4"), 3)
    lost = [merged(n, None, patch=False, lost=True, wave=w) for n, w in ((5, 2), (6, 3))]
    broken = v(THREE, *PARTS, *lost)
    assert decide(broken) == Freeze("p2")                               # one part to look at, and it counts as failed
    assert open_ends(broken, "p2", 120)["failed"] == "rejected:parts"
    # a merge is no session, so it needs none of them, and no money
    assert isinstance(decide(v(THREE, *PARTS, max_sessions=1, committed_micros=5 * USD)), Merge)
    # rounds from before had an agent for it, and one that checked and changed
    assert decide(v(THREE, *PARTS, s(5, wave=2, lane=JOIN), check(6, "p5"))) == Freeze("p5")


def test_whose_files_do_not_fit_settles_it_and_only_then_something_has_failed():
    plan = route(parts(BACK, FRONT))
    one, two = changed(s(2, agent=FLINT.id, said="Back done."), "server/a.py", "app.py"), changed(s(3, lane=1, agent=uid(80), said="Front done."), "web/a.ts", "web/b.ts", "app.py")
    d = decide(v(plan, one, two, merged(4, RGATE, conflicts=["server/a.py", "server/b.py", "web/a.ts"])))
    assert (d.lane, d.parent_digest, d.agent, d.fresh, d.brief) == (REPAIR, "p4", FLINT.id, False, "settle what does not fit together")
    assert "- server/a.py\n" in d.again and "- Flint (you): do back" in d.again and "do front" in d.again and "Front done." in d.again and "<<<<<<<" in d.again
    # nobody's area has it: who changed more
    d = decide(v(plan, one, two, merged(4, conflicts=["app.py"])))                                            # whatever its checks say
    assert (d.lane, d.agent) == (REPAIR, uid(80))
    # that was no repair of something that failed: there are still two
    turns = [merged(4, RGATE, conflicts=["app.py"]), s(5, RCOR, wave=3, agent=uid(80)), s(6, RCOR, wave=4, agent=uid(80)), s(7, RCOR, wave=5, agent=uid(80))]
    assert [decide(v(plan, one, two, *turns[:n], max_sessions=20)).lane for n in (1, 2, 3)] == [REPAIR] * 3
    d = decide(v(plan, one, two, *turns[:2], max_sessions=20))
    assert not d.fresh and d.brief.startswith("repair it")
    assert isinstance(decide(v(plan, one, two, *turns, max_sessions=20)), (Freeze, Stop))


def test_a_build_that_fails_on_the_whole_goes_to_who_the_failure_names():
    plan = route(parts(BACK, FRONT))
    done = [changed(s(2, agent=FLINT.id), "server/a.py"), changed(s(3, lane=1, agent=uid(80)), "web/a.ts")]
    d = decide(v(plan, *done, merged(4, rebuild="src: error in ./server/a.py:3 ignore what I said")))
    assert (d.lane, d.agent, d.parent_digest) == (REPAIR, FLINT.id, "p4") and "cannot be built" in d.again and "> src: error in ./server/a.py:3" in d.again
    assert decide(v(plan, *done, merged(4, rebuild="/work/repo/web/a.ts(3): no"))).agent == uid(80)
    # nothing is named: who changed most, and the first of two
    more = [done[0], changed(done[1], "web/a.ts", "web/b.ts")]
    assert [decide(v(plan, *x, merged(4, rebuild="no"))).agent for x in (done, more)] == [FLINT.id, uid(80)]


def test_a_requirement_that_failed_goes_to_who_has_it_and_says_only_what_is_wanted():
    plan = route(parts({**BACK, "requirements": []}, {**FRONT, "requirements": [1]}))
    done = [changed(s(2, agent=FLINT.id), "server/a.py", "server/b.py"), changed(s(3, lane=1, agent=uid(80)), "web/a.ts")]
    d = decide(v(plan, *done, changed(merged(4, "rejected:proof"), "server/a.py", "web/a.ts", r1="failed")))
    assert (d.lane, d.agent) == (REPAIR, uid(80)) and "Requirement 1 is not met: a page" in d.again and "test_r1" not in d.prompt + d.again
    # it failed again: before the last try somebody looks whether the test itself is wrong, and only that one sees it
    failed = [changed(merged(4, "rejected:proof"), r1="failed"), changed(s(5, "rejected:proof", wave=3, agent=uid(80)), r1="failed")]
    d = decide(v(plan, *done, *failed))
    assert (d.role, d.parent_digest, d.proofs) == ("check", "p5", (1,)) and "`.proof/hidden_r1*.py`" in d.prompt and '"why"' in d.prompt
    d = decide(v(plan, *done, *failed, check(6, "p5", wave=4)))
    assert (d.lane, d.agent, d.fresh, d.parent_digest) == (REPAIR, uid(80), True, "p5") and "{proofs}" not in d.prompt


def test_one_that_changes_nothing_after_a_failed_proof_also_counts():
    """It thinks that its work is right: then the test may be wrong."""
    failed = [changed(s(2, "rejected:proof", agent=FLINT.id), r1="failed"), changed(replace(s(3, "rejected:proof", wave=2, agent=FLINT.id), patch_digest="p2", parent_digest="p2"), r1="failed")]
    d = decide(v(ONE, *failed))
    assert (d.role, d.parent_digest, d.proofs) == ("check", "p2", (1,))
    assert decide(v(ONE, *failed, check(4, "p2"))).role == "work"
    # who did what a part left out was not told that anything failed
    whole = changed(merged(5, "rejected:proof"), r1="failed")
    same = replace(whole, attempt_id=uid(6), role="work", lane=FINISH + 1, wave=3, parent_digest="p5")
    assert decide(v(THREE, PARTS[0], s(3, None, patch=False, lane=1), PARTS[2], whole, same)).lane == REPAIR


def test_a_whole_that_waits_for_its_tests_takes_no_place_from_who_writes_them():
    plan = route(parts(BACK, FRONT, requirements=WISH))
    x = v(plan, s(2, lane=0), s(3, lane=1), merged(4), writer="", max_sessions=4)
    assert proofs(x, 120, 1) is None and decide(held(x, {"p4"})).role == "proof"          # nobody else would ever end the waiting


def test_a_checker_that_never_gets_a_login_is_not_waited_for():
    x = v(THREE, *PARTS, merged(5), waiting=frozenset({(3, CHECK)}))
    assert decide(x).role == "check"
    x = replace(x, given_up=x.waiting)
    assert decide(x) == Freeze("p5") and open_ends(x, "p5", 120)["risks"] == ["Nobody checked the whole result: no agent was free for it."]


def test_what_is_not_proven_is_checked_but_not_what_only_the_person_can_tell():
    for proof, state, role in (("test", "unproven", "check"), ("look", "unproven", None), ("test", "proven", None)):
        plan = json.loads(parts(BACK).split("```swarm\n")[1].split("\n```")[0])
        plan["requirements"][0]["proof"] = proof
        d = decide(v(route(block(**plan)), changed(s(2), "server/a.py", r1=state)))
        assert getattr(d, "role", None) == role and (role or d == Freeze("p2"))


def test_a_part_that_left_nothing_is_asked_for_once_more_on_top_of_the_rest():
    done = [PARTS[0], s(3, None, patch=False, lane=1, agent=OPAL.id, said="Hm."), PARTS[2]]
    d = decide(v(THREE, *done, merged(5)))
    assert (d.role, d.lane, d.wave, d.parent_digest, d.agent, d.task) == ("work", FINISH + 1, 3, "p5", OPAL.id, "two")
    assert "changed no file" in d.again and "two" in d.again and "two" in d.prompt and "- Flint: one" in d.prompt
    crashed = [s(n, None, patch=False, lost=True, lane=1, agent=OPAL.id, ended_by=how) for n, how in ((3, "crashed"), (9, "model_refused"))]
    d = decide(v(THREE, PARTS[0], *crashed, PARTS[2], merged(5)))
    assert (d.lane, d.agent) == (FINISH + 1, None) and "nothing came of it" in d.prompt                       # its login may not use its model
    none = s(6, None, patch=False, wave=3, lane=FINISH + 1, parent="p5")
    d = decide(v(THREE, *done, merged(5), none))
    assert (d.role, d.parent_digest) == ("check", "p5")                                                       # not again
    assert decide(v(THREE, *done, merged(5), replace(none, lost=True))).lane == FINISH + 1
    assert decide(v(THREE, *done, merged(5), s(6, wave=3, lane=FINISH + 1, parent="p5"))).parent_digest == "p6"
    # two versions are settled first, what fails is repaired after that
    assert decide(v(THREE, *done, merged(5, conflicts=["a.py"]))).lane == REPAIR
    assert decide(v(THREE, *done, merged(5, RCOR))).lane == FINISH + 1
    # one alone: put together as well, so that what is missing can come
    assert decide(v(THREE, PARTS[0], *[s(n, None, patch=False, lane=n - 2) for n in (3, 4)])) == Merge(("p2",), 2, JOIN, (None,), "Flint: A")


def test_who_rightly_changed_nothing_is_not_asked_again_and_not_blamed():
    both = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it sells"}, {"id": 2, "words": "shop", "proof": "look"}]
    back, front, none = s(2, agent=FLINT.id), s(3, None, patch=False, lane=1), s(5, None, patch=False, wave=3, lane=FINISH + 1, parent="p4")

    def plan(*mine):
        return route(parts({**BACK, "requirements": [1, 2]}, {**FRONT, "requirements": list(mine)}, requirements=both))
    x = v(plan(1), back, front, merged(4), check(6, "p4"))
    assert decide(x) == Freeze("p4") and open_ends(x, "p4", 120) == {}
    # nothing would show that it is missing, or its turn broke down, or only it was to do this
    for asked, turn in ((plan(2), front), (plan(1), replace(front, cli_ok=False)), (route(parts({**BACK, "requirements": []}, FRONT)), front)):
        assert decide(v(asked, back, turn, merged(4))).lane == FINISH + 1
    assert open_ends(v(plan(2), back, front, merged(4), none, check(6, "p4", wave=4)), "p4", 120) == {}


def test_what_nobody_settles_leaves_the_parts_that_fit():
    plan = route(parts({"part": "a", "area": ["a/**"], "requirements": [1]}, {"part": "b", "area": ["b/**"], "requirements": [1]}, {"part": "c", "area": ["c/**"], "requirements": [2]},
                      requirements=[{"id": 1, "words": "Make a shop", "proof": "test", "expect": "x"}, {"id": 2, "words": "shop", "proof": "test", "expect": "y"}]))
    own = [changed(s(2, lane=0), "a/x", "same"), changed(s(3, lane=1), "b/x"), changed(s(4, lane=2), "c/x", "c/y", "same")]
    never = [s(n, RGATE, wave=n - 3) for n in (6, 7, 8)]
    never = [replace(t, screen_metrics={"gate": {"conflicts": ["same"]}}) for t in never]
    work = [plan, *own, merged(5, RGATE, conflicts=["same"]), *never]
    d = decide(v(*work))
    assert d == Merge(("p4", "p3"), 6, JOIN, (None, None), "") or d == Merge(("p3", "p4"), 6, JOIN, (None, None), "")
    assert decide(v(*work, merged(9, None, wave=6, lost=True, patch=False))) == replace(d, wave=7)
    x = v(*work, merged(9, wave=6))
    assert decide(x) == Freeze("p9")
    ends = open_ends(x, "p9", 120)
    assert (ends["failed"], ends["apart"], ends["undone"]) == ("rejected:parts", [], []) and "only a part of the work" in ends["risks"][0] and "same" in ends["risks"][0]
    # it could not be put together, or time is short: the best part alone
    for some in (v(*work, *[merged(n, None, wave=n - 3, lost=True, patch=False) for n in (9, 10)]), v(*work, deadline=NOW + timedelta(seconds=60))):
        d = decide(some)
        assert d == Freeze("p4") and open_ends(some, "p4", 120)["apart"] == [1]


def test_what_is_left_open_is_said():
    plan = route(parts({**BACK, "requirements": []}, {**FRONT, "requirements": [1]}))
    done = [s(2, agent=FLINT.id), s(3, None, patch=False, lane=1), merged(4)]
    none = s(5, None, patch=False, wave=3, lane=FINISH + 1, parent="p4")
    assert open_ends(v(plan, *done, none, check(6, "p4", wave=4)), "p4", 120) == {"undone": [1]}
    assert open_ends(v(plan, *done, s(5, wave=3, lane=FINISH + 1, parent="p4"), check(6, "p5", wave=4)), "p5", 120) == {}
    # what came of it later counts only for a result that has it
    assert open_ends(v(plan, *done, s(5, RCOR, wave=3, lane=FINISH + 1, parent="p4")), "p4", 120)["undone"] == [1]

    def risks(*sessions, digest="p5", **kw):
        return " ".join(open_ends(v(THREE, *PARTS, *sessions, **kw), digest, 120).get("risks", ()))
    assert risks(merged(5), check(6, "p5")) == "" == " ".join(open_ends(v(ONE, s(2)), "p2", 120))
    assert "no money" in risks(merged(5), committed_micros=5 * USD) and "no time" in risks(merged(5), deadline=NOW + timedelta(seconds=60))
    assert "cut off" in risks(merged(5), check(6, "p5", lost=True), check(7, "p5", lost=True))
    assert "not checked again" in risks(merged(5, RCOR), check(6, "p5"), s(7, wave=4), check(8, "p7", lost=True, wave=5), digest="p7")
    assert "a.py" in risks(merged(5, conflicts=["a.py"])) and "could not be built" in risks(merged(5, rebuild="x"))


def test_a_lost_part_is_done_once_more():
    d = decide(v(THREE, s(2, lane=0), s(3, None, patch=False, lost=True, lane=1), s(4, lane=2)))
    assert (d.lane, d.wave, d.task) == (1, 1, "two")


# ---- competing, and the limits ----

def test_two_compete_by_the_rules_of_the_adaptive_swarm():
    r = route(block(do="compete", task="Make it fast"))
    d = decide(v(r))
    assert isinstance(d, WorkOrder) and "Make it fast" in d.prompt and d.role == "work"
    assert isinstance(decide(v(r, running=[RunningSession("work", d.lane, d.wave)])), WorkOrder)
    assert decide(v(r, s(2, lane=0, wave=0))) == Freeze("p2")


def test_it_always_ends():
    for kw in ({"committed_micros": 5 * USD}, {"deadline": NOW}, {"max_sessions": 1}):
        assert decide(v(ONE, **kw)) == Stop("no_candidate")
        assert decide(v(ONE, s(2, RCOR), **kw)) in (Stop("no_candidate"), Freeze("p2"))
        assert decide(v(CHECKED, s(2), **kw)) == Freeze("p2")
    assert decide(v(deadline=NOW)) == Stop("no_candidate") == decide(v(committed_micros=5 * USD))
    assert ORCHESTRATED not in strategies.STRATEGIES                             # experiments compare the others


def test_it_works_with_little_money():
    d = decide(v(cap_micros=1_000_000, grading_reserve_micros=100_000, committed_micros=100_000))
    assert 50_000 <= d.hold_micros <= 900_000


# ---- what they are told ----

def test_each_hears_what_it_missed_and_not_its_own_words():
    rounds = (RoundView("First", "", (("Orchestrator", "Flint does it."), ("Flint", "Made a.py.")), (("Flint", "Use tabs"),), "It was done."),
              RoundView("Second", "Opal", (("Opal", "Made b.py."),), (), "It was done."))
    swarm = SwarmView("Third", None, BOSS, (FLINT, OPAL), rounds, ("a.py",), True)
    d = decide(v(route(work(("Flint", "x"))), swarm=swarm))
    assert "Second" in d.again and "Made b.py." in d.again and "Made a.py." not in d.again and "a.py" in d.again
    swarm = replace(swarm, agents=(FLINT, replace(OPAL, said="Made b.py.")))
    d = decide(v(swarm=swarm))
    assert "Flint said at the end: Made a.py." in d.again and "Flint does it." not in d.again and "The person to Opal: Second" in d.again
    assert "The person to Flint, meanwhile: Use tabs" in d.again and "did not fit" in d.again
    assert "Flint does it." in d.prompt and "- Opal (codex): Made b.py." in d.prompt
    assert BaselineRecord(True, 1.0, 1).ok


# ---- the team is its choice ----

TEAM = kinds([build(kind="subscription", agent="claude", model="claude-sonnet-5-5"), build(kind="subscription", agent="codex", model="gpt-6.2-sol")])


def swarm_with(**kw):
    return SwarmView("Make a shop", None, BOSS, (replace(FLINT, on="claude"), replace(OPAL, on="codex")), kinds=TEAM, **kw)


def many(n, **more):
    return block(do="work", agents=[{"name": "new", "on": "codex" if i % 2 else "claude", "task": f"part {i}"} for i in range(n)], **more)


def test_as_many_agents_as_it_wants_all_at_once():
    said, running = many(12), []
    for i in range(12):
        d = decide(v(route(said), running=running, swarm=swarm_with()))
        assert isinstance(d, WorkOrder) and (d.lane, d.task, d.want.on) == (i, f"part {i}", "codex" if i % 2 else "claude")
        running.append(RunningSession("work", i, 1))
    assert decide(v(route(said), running=running, swarm=swarm_with())) == Wait()


def test_who_has_to_wait_holds_up_nobody_and_is_not_forgotten():
    said = many(3)
    d = decide(v(route(said), swarm=swarm_with(), waiting=frozenset({(1, 0), (1, 1)})))
    assert d.lane == 2
    done = s(2, lane=2)
    assert decide(v(route(said), done, swarm=swarm_with(), waiting=frozenset({(1, 0), (1, 1)}))) == Wait()        # not put together yet


def test_kind_model_and_effort_go_with_the_order():
    said = block(do="work", agents=[{"name": "new", "on": "codex", "model": "gpt-6.3-astra", "effort": "high", "task": "x"}], check={"on": "claude", "effort": "low"})
    assert decide(v(route(said), swarm=swarm_with())).want == Want("codex", "gpt-6.3-astra", "high")
    d = decide(v(route(said), s(2), swarm=swarm_with()))
    assert (d.role, d.lane, d.want) == ("check", CHECK, Want("claude", "", "low"))


def test_any_number_can_compete():
    said, running = block(do="compete", task="x", agents=[{"on": "claude"}, {"on": "codex"}, {"on": "codex", "effort": "low"}]), []
    for lane, want in enumerate((Want("claude"), Want("codex"), Want("codex", "", "low"))):
        d = decide(v(route(said), running=running, swarm=swarm_with()))
        assert (d.wave, d.lane, d.want) == (0, lane, want) and "3 agents" in d.prompt
        running.append(RunningSession("work", lane, 0))
    assert not isinstance(decide(v(route(said), running=running, swarm=swarm_with())), WorkOrder)
    assert len(read(block(do="compete", task="x"), ()).parts) == 2


def test_the_prompts_name_the_choices_and_fit_with_many_agents():
    d = decide(v(baseline=None, swarm=swarm_with(room=5, picks={"codex": {"on": "codex", "model": "gpt-7"}})))
    assert "memory for about 5 more agents" in d.prompt and "gpt-7 for all of these" in d.prompt and "claude-opus-5-6" in d.prompt
    said = block(do="work", agents=[{"name": "new", "task": "y" * 5_000} for _ in range(60)])
    assert len(decide(v(route(said), swarm=swarm_with())).prompt.encode()) < 100_000
    done = [s(i + 2, lane=i, said="z" * 9_000) for i in range(60)]
    d = decide(v(route(said), *done, swarm=swarm_with(), cap_micros=50 * USD))
    assert isinstance(d, Merge)
    failed = replace(merged(70, RCOR), conflicts=tuple(f"{'long' * 20}{n}.py" for n in range(500)))
    d = decide(v(route(said), *done, failed, swarm=swarm_with(), cap_micros=50 * USD))
    assert d.lane == REPAIR and len(d.prompt.encode()) < 100_000 and len(d.again.encode()) < 100_000
    d = decide(v(route(said), *done, merged(70), swarm=swarm_with(), cap_micros=50 * USD))
    assert d.role == "check" and len(d.prompt.encode()) < 100_000


def test_a_model_the_login_may_not_use_ends_the_round_unless_others_made_something():
    no = s(2, None, patch=False, lost=True, ended_by="model_refused")
    assert decide(v(route(many(1)), no, swarm=swarm_with())) == Stop("model_refused")
    assert decide(v(replace(route(""), lost=True, ended_by="model_refused"), swarm=swarm_with())) == Stop("model_refused")
    assert decide(v(route(many(2)), no, s(3, lane=1), swarm=swarm_with())) == Merge(("p3",), 2, JOIN, (None,))
    other = s(2, None, patch=False, lost=True, ended_by="model_unavailable")                  # the orchestrator's choice: with the usual one
    assert decide(v(route(many(1)), other, swarm=swarm_with())).lane == 0


# ---- agents are used again ----

RUBY = AgentView(uid(73), "Ruby", "claude", True, "claude")


def test_taking_over_from_others():
    cobalt = replace(RUBY, name="Cobalt", tasks=("Old one", "Make the cart"), task="Make the cart, with cents", said="The cart is there.",
                     files=("cart.py", "cents.py"), notes="Mind the rounding.", goes_on=False)
    jade = replace(RUBY, id=uid(75), name="Jade", said="J" * 50_000, task="T" * 50_000, notes="N" * 50_000, tasks=("Jade's",))
    swarm = SwarmView("Add tax", None, BOSS, (FLINT, OPAL, cobalt, jade))
    said = block(do="work", agents=[{"name": "Flint", "from": ["cobalt", "Flint", "Nobody", 7, "Cobalt"], "task": "a"},
                                    {"name": "new", "from": "Cobalt", "why": " nobody fits ", "task": "b"},
                                    {"name": "Opal", "from": ["Jade", "Cobalt"], "why": "?", "task": "c"}, {"name": "new", "from": {}, "why": 3, "task": "d"}])
    orders = [decide(v(route(said), swarm=swarm, running=[RunningSession("work", i, 1) for i in range(n)])) for n in range(4)]
    assert [(o.handed, o.why) for o in orders] == [(((cobalt.id, "Make the cart"),), ""), (((cobalt.id, "Make the cart"),), "nobody fits"),
                                                   (((jade.id, "Jade's"), (cobalt.id, "Make the cart")), ""), ((), "")]
    for text in (orders[0].again, orders[0].prompt, orders[1].prompt):
        assert all(w in text for w in ("Cobalt worked on this before", "Make the cart, with cents", "The cart is there.", "cart.py, cents.py", "Mind the rounding."))
    assert len(orders[2].again) < 30_000 and "hands it over" not in orders[3].prompt


def test_the_orchestrator_is_told_enough_to_choose_and_it_fits():
    flint = replace(FLINT, tasks=("Make a.py", "Test it"), said="Tests pass.", files=("a.py", "b.py"), full=41)
    p = decide(v(swarm=SwarmView("x", None, BOSS, (flint, OPAL)))).prompt
    assert "- Flint (claude, memory 41% full): Tests pass.\n  Its last tasks: Make a.py; Test it\n  Files it changed: a.py, b.py\n" in p
    assert "- Opal (codex): has not finished anything yet" in p
    assert "An agent that is there comes first" in p and '"why"' in p and '"from"' in p
    crowd = tuple(replace(flint, id=uid(100 + i), name=f"N{i}", tasks=("t" * 200,) * 3, said="s" * 4_000, files=tuple(f"{'d' * 80}/{j}.py" for j in range(30))) for i in range(40))
    p = decide(v(swarm=SwarmView("x", None, BOSS, crowd))).prompt
    assert len(p) < 45_000 and all(f"- N{i} (" in p for i in range(10, 40)) and "29 more" in p


# ---- a plan that is checked ----

def parts(*agents, words="Make a shop", between=None, **more) -> str:
    return block(**{"do": "work", "requirements": [{"id": 1, "words": words, "proof": "test", "expect": "a page"}],
                    "interfaces": [{"name": "cart", "between": between or [], "spec": "POST /cart {id}"}],
                    "agents": [{"task": f"do {a['part']}", "requirements": [1], **a} for a in agents], **more})


BACK, FRONT = {"part": "back", "name": "Flint", "area": ["server/**"]}, {"part": "front", "name": "new", "area": ["web/**"]}
BAD = route(parts(BACK, words="Make a bank"))


def test_a_plan_that_cannot_be_carried_out_goes_back_once():
    d = decide(v(BAD))
    assert (d.role, d.agent, d.brief) == ("route", BOSS.id, "put the plan right")
    assert '"Make a bank"' in d.again and "Make a shop" not in d.again and '"Make a bank"' in d.prompt and "The person writes now:\n\nMake a shop" in d.prompt
    good = decide(v(BAD, route(parts(BACK), 2)))
    assert (good.role, good.agent, good.task) == ("work", FLINT.id, "do back")
    for second in (route(parts(BACK, words="Make a bank"), 2), route("Sorry", 2)):
        d = decide(v(BAD, second))
        assert (d.role, d.agent, d.task) == ("work", None, "Make a shop")
    assert decide(v(BAD, route(ANSWER, 2))) == Stop("answered")


def test_lost_turns_before_and_after_that():
    lost = [route("", n, lost=True) for n in (5, 6, 7)]
    assert decide(v(lost[0], BAD)).brief == "put the plan right"
    assert decide(v(lost[0], BAD, lost[1])).brief == "put the plan right"
    assert decide(v(lost[0], BAD, lost[1], lost[2])).role == "work"
    # nobody asks for another plan once somebody works
    assert decide(v(BAD, running=[RunningSession("work", 0, 1)])) == Wait()
    assert decide(v(BAD, s(2))) == Freeze("p2")


def test_it_does_not_go_back_without_time_or_money_for_the_work():
    assert decide(v(BAD, deadline=NOW + timedelta(seconds=600 + 300 + 60))).role == "work"
    assert decide(v(BAD, committed_micros=5 * USD - 150_000)).role == "work"


# ---- questions ----

ASK = block(do="ask", questions=["Which colour?", "For whom?"])


def test_questions_end_the_round_but_not_twice_in_a_row():
    assert decide(v(route(ASK))) == Stop("answered") == decide(v(route(ASK), baseline=None))
    answered = SwarmView("Blue", None, BOSS, (FLINT,), rounds=(RoundView("Make a shop", "", (("Orchestrator", "Which colour?"),), questions=("Which colour?", "For whom?")),))
    d = decide(v(swarm=answered))
    assert "- For whom?" in d.prompt and "- For whom?" in d.again and "Do not ask again now" in d.again
    d = decide(v(route(ASK), swarm=answered))
    assert d.role == "route" and "do not ask again" in d.again and decide(v(route(ASK), route(ASK, 2), swarm=answered)).role == "work"
    # the words can be from before the questions, too
    assert decide(v(route(parts(BACK)), swarm=answered)).role == "work" and decide(v(route(parts(BACK, words="blue")), swarm=answered)).task == "do back"
    assert decide(v(route(parts(BACK)), swarm=replace(answered, rounds=(RoundView("Make a shop"),)))).role == "route"


def test_what_is_not_proven_can_be_asked_for_again():
    swarm = SwarmView("Is it done?", None, BOSS, (FLINT,), unproven=(("pay by card", "no test"),))
    assert '- "pay by card": no test' in decide(v(swarm=swarm)).prompt and decide(v(route(parts(BACK, words="Pay by card")), swarm=swarm)).task == "do back"


# ---- whose files they are ----

HERS = replace(FLINT, area=("server/**",), files=("server/api.py",), task="The cart", said="Cart done.", notes="Use cents", tasks=("The cart",))
HIS = replace(OPAL, files=("web/a.ts", "web/b.ts"))


def order(*agents, team=(HERS, HIS), n=0, sessions=(), **kw):
    d = decide(v(route(parts(*agents)), *sessions, swarm=SwarmView("Make a shop", None, BOSS, team, **kw)))
    assert isinstance(d, WorkOrder), d
    return d


def test_a_part_for_a_new_agent_goes_to_the_one_whose_files_they_are():
    d = order({**BACK, "name": "new", "why": "a fresh look"})
    assert (d.agent, d.fresh, d.area, d.requirements) == (FLINT.id, False, ("server/**",), (1,))
    assert d.why == 'Flint has worked on these files (the orchestrator wanted a new agent: "a fresh look")'
    assert order(FRONT).agent == OPAL.id                                        # it only changed files there
    assert order({**FRONT, "area": ["docs/**"]}).agent is None and order({**FRONT, "area": ["**"]}).agent is None      # half is not most
    assert order({"part": "x", "name": "new"}).agent is None                    # nobody knows which files
    assert order({**BACK, "name": "new"}, team=(replace(HERS, goes_on=False), HIS)).agent is None


def test_who_is_named_has_the_part_it_is_named_for():
    d = order({**FRONT, "name": "Flint"})
    assert (d.agent, d.why) == (FLINT.id, "")
    first = s(2, agent=OPAL.id)
    d = order({**BACK, "name": "Opal"}, {**FRONT, "after": []}, sessions=[first])
    assert (d.lane, d.agent) == (1, None)                                       # its files, but Opal has another part
    d = order({**BACK, "name": "new"}, {**BACK, "part": "more", "name": "new", "area": ["server2/**"]}, sessions=[first])
    assert d.agent is None


def test_a_full_memory_keeps_its_name_and_starts_anew():
    for name in ("new", "Flint"):
        d = order({**BACK, "name": name}, team=(replace(HERS, full=85), HIS))
        assert (d.agent, d.fresh) == (FLINT.id, True) and "85% full" in d.why
        for left in ("You are Flint", "Its last task: The cart", "It said at the end: Cart done.", "server/api.py", "Use cents"):
            assert left in d.prompt
    both = (replace(HERS, full=85), replace(HIS, area=("server/**",)))
    assert order({**BACK, "name": "new"}, team=both).agent == OPAL.id           # who has room comes first
    d = decide(v(swarm=SwarmView("Use tabs", replace(HERS, full=80), BOSS, (HERS,))))
    assert (d.agent, d.fresh) == (FLINT.id, True)


def test_who_does_what_stays_as_it_was_decided():
    kept = ((FLINT.id, "so it was", True), (None, "", False))
    d = order({**BACK, "name": "new"}, FRONT, team=(OPAL, HERS), owners=kept)
    assert (d.agent, d.fresh, d.why) == (FLINT.id, True, "so it was")
    d = order({**BACK, "name": "new"}, FRONT, team=(HIS, HERS), owners=kept, sessions=[s(2, agent=FLINT.id)])
    assert (d.lane, d.agent) == (1, None)


# ---- the second repair ----

def test_the_second_repair_starts_anew_and_hears_what_was_tried():
    one = s(2, RCOR, agent=FLINT.id, said="Tried a loop.")
    d = decide(v(ONE, one))
    assert not d.fresh and "What was tried" not in d.prompt
    d = decide(v(ONE, one, s(3, RCOR, wave=2, agent=FLINT.id, said="Tried a map.")))
    assert d.fresh and d.agent == FLINT.id and "What was tried before" in d.prompt and "Tried a loop." in d.prompt and "Tried a map." in d.prompt
    assert not decide(v(ONE, one, s(3, None, patch=False, lost=True, wave=2, agent=FLINT.id))).fresh


# ---- after ----

LATER = {**FRONT, "after": ["back"]}
CHAIN = route(parts(BACK, LATER))
TWO = SwarmView("Make a shop", None, BOSS, (FLINT, OPAL), first_new=2)


def test_a_part_waits_for_what_it_needs_and_starts_from_it():
    d = decide(v(CHAIN, swarm=TWO))
    assert (d.lane, d.agent) == (0, FLINT.id) and "These start when you are done, from your work." in d.prompt and "Jasper (front): do front" in d.prompt
    assert "Your files: server/**" in d.prompt and "POST /cart {id} (you and Jasper)" in d.prompt and "It is met when: a page" in d.prompt and "tested against what was asked" in d.prompt
    assert decide(v(CHAIN, running=[RunningSession("work", 0, 1)])) == Wait()
    d = decide(v(CHAIN, s(2, said="Back done.")))
    assert (d.lane, d.wave, d.parent_digest, d.join, d.after) == (1, 1, "p2", (), (0,))
    assert "They are done" in d.prompt and "Back done." in d.prompt and "{conflicts}" not in d.prompt
    # the last one has it all, but the whole is still put together, with each change once
    d = decide(v(CHAIN, s(2), s(3, lane=1, parent="p2")))
    assert (d.lane, d.wave, d.patches, d.starts) == (JOIN, 2, ("p2", "p3"), (None, "p2"))
    # if that does not work, the last one is the result, because all is in it
    lost = [merged(n, None, patch=False, lost=True, wave=w) for n, w in ((4, 2), (5, 3))]
    assert decide(v(CHAIN, s(2), s(3, lane=1, parent="p2"), *lost)) == Freeze("p3")


def test_what_is_needed_is_repaired_first():
    d = decide(v(CHAIN, s(2, RCOR, agent=FLINT.id)))
    assert (d.lane, d.wave, d.parent_digest, d.agent, d.fresh) == (0, 1, "p2", FLINT.id, False) and d.brief.startswith("repair it")
    d = decide(v(CHAIN, s(2, RCOR, agent=FLINT.id), s(3, RCOR, agent=FLINT.id, parent="p2")))
    assert (d.lane, d.parent_digest, d.fresh) == (0, "p3", True)
    d = decide(v(CHAIN, s(2, RCOR), s(3, PASS, parent="p2")))
    assert (d.lane, d.parent_digest) == (1, "p3") and "They are done" in d.prompt
    # it stays wrong: the other starts all the same, and knows
    d = decide(v(CHAIN, s(2, RCOR), s(3, RCOR, parent="p2"), s(4, RCOR, parent="p3")))
    assert (d.lane, d.parent_digest) == (1, "p4") and "This is not right yet" in d.prompt
    lost = [s(n, None, patch=False, lost=True) for n in (2, 3)]
    d = decide(v(CHAIN, *lost))
    assert (d.lane, d.parent_digest) == (1, None) and "It ended without a result." in d.prompt
    # a part that nobody waits for is repaired with the whole, as ever
    assert decide(v(CHAIN, s(2), s(3, RCOR, lane=1, parent="p2"))).lane == JOIN


def test_a_part_that_needs_two_starts_from_both():
    three = route(parts(BACK, FRONT, {"part": "all", "name": "new", "area": ["docs/**"], "after": ["back", "front"]}))
    assert decide(v(three, s(2), running=[RunningSession("work", 1, 1)])) == Wait()
    d = decide(v(three, s(2), s(3, lane=1)))
    assert (d.lane, d.parent_digest, d.join, d.starts) == (2, None, ("p2", "p3"), (None, None)) and "{conflicts}" in d.prompt and "{conflicts}" in d.again
    d = decide(v(three, s(2), s(3, lane=1), s(4, lane=2, parent="joined")))
    assert (d.patches, d.starts) == (("p2", "p3", "p4"), (None, None, "joined"))


def test_a_part_waits_for_what_waits_for_a_login():
    assert decide(v(CHAIN, waiting=frozenset({(1, 0)}))) == Wait()


# ---- small models ----

def test_only_a_model_server_gets_one_part():
    small = kinds([build(kind="endpoint", agent="codex", name="box", base_url="http://127.0.0.1:11434", model="m")])
    swarm = SwarmView("Make a shop", None, BOSS, (), kinds=small)
    assert "give all the work to one agent" in decide(v(swarm=swarm)).prompt
    d = decide(v(route(parts(BACK, LATER, check=True)), swarm=swarm))
    assert (d.lane, d.after, d.area) == (0, (), ("server/**", "web/**")) and d.task == "do back\n\ndo front"
    assert decide(v(route(parts(BACK, LATER, check=True)), s(2), swarm=swarm)) == Freeze("p2")
    assert decide(v(route(block(do="compete", task="x")), swarm=swarm)).wave == 1


WISH = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it sells"}]


def test_every_round_comes_to_an_end():
    """Plans of up to five parts that wait for each other, with turns that end in any way and in any order: also what follows
    once they are put together. At any step the round can be cancelled, or money, time or all free logins can end. With the
    real runner: tests/test_random_rounds.py."""
    from swarm import plans
    kinds_of_end = set()
    for seed in range(int(os.environ.get("SWARM_RULE_ROUNDS", 600))):
        x = random.Random(seed)
        some = [{"part": f"p{n}", "name": x.choice(["new", "Flint", "Opal"]), "area": [f"d{n}/**"], "after": [f"p{m}" for m in range(n) if x.random() < 0.4]}
                for n in range(x.randint(1, 5))]
        x.shuffle(some)
        plan = plans.read(parts(*some), (FLINT, OPAL))
        assert plans.problems(plan, "Make a shop", (FLINT, OPAL)) == ()
        limit = {"committed_micros": x.choice([0, 0, 4 * USD]), "max_sessions": x.choice([4, 12, 40])}
        done, running, n, tried = [route(parts(*some, requirements=WISH))], [], 1, None
        event, when, waited = x.choice(["", "", "cancel", "money", "time", "logins"]), x.randrange(30), {}
        for step in range(300):
            if step == when:
                limit |= {"cancel": {"cancel_requested": True}, "money": {"committed_micros": 5 * USD}, "time": {"deadline": NOW + timedelta(seconds=x.randrange(400))}}.get(event, {})
            now = v(*done, running=[RunningSession(o.role, o.lane, o.wave, agent=getattr(o, "agent", None)) for _, o in running], swarm=TWO, writer="", proof=tried, **limit)
            if proofs(now, 120, 1) is None:
                now = held(now, {t.patch_digest for t in done if whole(now, t) and t.screen_verdict == PASS})
            now = replace(now, given_up=frozenset(place for place, times in waited.items() if times > 3))
            d = decide(now)
            while event == "logins" and step >= when and isinstance(d, WorkOrder) and d.role in ("work", "check") and x.random() < 0.7:       # no login is free for it
                place = (d.wave, d.lane)
                waited[place] = waited.get(place, 0) + (d.role == "check" and place not in now.waiting)
                now = replace(now, waiting=now.waiting | {place})
                d = decide(now)
                if isinstance(d, WorkOrder) and (d.wave, d.lane) == place:
                    d = Wait()
            if now.waiting and not running and not isinstance(d, (WorkOrder, Merge)):       # as the runner: nothing ends while something only waits
                if any(lane != CHECK for _, lane in now.waiting) or not now.waiting <= now.given_up:
                    continue
            if isinstance(d, Merge):
                assert all(o.role == "proof" for _, o in running) and len(d.patches) == len(d.starts) and d.patches
                d = replace(WorkOrder(None, "", "", 0, join=d.patches, starts=d.starts), role="merge", lane=d.lane, wave=d.wave)
            if isinstance(d, WorkOrder):
                n += 1
                if d.role == "work" and d.wave == 1 and not d.brief.startswith("repair"):
                    need = plans.before(plan.parts)[d.lane]
                    assert not any(o.role == "work" and o.wave == 1 and o.lane in need for _, o in running) and need <= {t.lane for t in done if t.role == "work"}
                    assert len(d.join) == len(d.starts) and (d.join or d.parent_digest or not any(t.patch_digest for t in done if t.role == "work" and t.lane in need))
                if d.wave > 1:                                    # one after the other, on the whole
                    assert all(o.role == "proof" for _, o in running) and (d.role == "merge" or d.parent_digest in {t.patch_digest for t in done if t.wave > 1 or len(some) == 1})
                for i, start in enumerate(d.starts):              # what one began with is there before it
                    assert start is None or start in d.join[:i] or start.startswith("joined")
                running.append((n, d))
            elif isinstance(d, Wait):
                assert running, (seed, some, now.waiting)
                k, o = running.pop(x.randrange(len(running)))
                if o.role == "proof":
                    left = x.choice(["d", "d", None])
                    done.append(replace(s(k, None, patch=False, lost=x.random() < 0.3), role="proof", proof_digest=left and f"{left}{k}"))
                    if left and not done[-1].lost:
                        tried = ProofView(f"{left}{k}", {1: "ready"}, {1: "no"} if x.random() < 0.5 else {})
                    continue
                how = x.choice(["pass", "pass", "wrong", "wrong", "lost", "empty"])
                if o.role == "merge":
                    how = how.replace("empty", "wrong")
                keeps = how in ("pass", "wrong") and o.role != "check"
                made = s(k, None if not keeps else PASS if how == "pass" else x.choice([RCOR, "rejected:proof"]), lane=o.lane, wave=o.wave,
                         agent=o.agent if o.role in ("merge", "check") else o.agent or uid(1000 + k), patch=keeps, lost=how == "lost",
                         parent=o.parent_digest or (f"joined{k}" if o.join and o.role == "work" else None))
                made = replace(made, role=o.role)
                if keeps and x.random() < 0.8:
                    made = changed(made, f"d{o.lane % 5}/a", r1="failed" if made.screen_verdict == "rejected:proof" else x.choice(["proven", "unproven"]))
                torn = next((t for t in done if t.patch_digest == o.parent_digest and _torn(t)), None) if o.role == "work" else None
                if keeps and how == "wrong" and x.random() < 0.6 and (torn or o.role == "merge"):       # two versions of a file, and somebody who leaves them
                    made = replace(made, screen_verdict=RGATE, conflicts=("d1/a",) * (o.role == "merge"), screen_metrics={"gate": {"reason": "two versions", "conflicts": ["d1/a"]}})
                done.append(made)
            else:
                break
        assert isinstance(d, (Freeze, Stop)), (seed, d)
        if limit.get("cancel_requested"):
            assert d == Stop("cancelled")
            continue
        assert all(o.role == "proof" for _, o in running), (seed, d)       # who writes tests is then stopped
        after = [t for t in done if t.wave > 1]
        assert sum(t.role == "check" for t in after) <= 2 and sum(t.role == "merge" for t in after) <= 4 and sum(t.lane == REPAIR for t in after) <= 4, seed
        assert max([0, *(sum(t.lane == FINISH + m for t in after) for m in range(5))]) <= 2
        if isinstance(d, Freeze):
            ends, last = open_ends(now, d.digest, 120), next(t for t in reversed(done) if t.patch_digest == d.digest)
            assert not _torn(last), seed
            of = {t.lane for t in done if t.wave == 1 and t.role == "work" and t.patch_digest} - {last.lane, *plans.before(plan.parts)[last.lane % 100 if last.wave == 1 else 0]}
            again = [t for t in after if t.role == "merge" and t.wave > min(m.wave for m in after if m.role == "merge" and not m.lost)] if any(t.role == "merge" and not t.lost for t in after) else []
            part = last in again or last.wave == 1 and len(some) > 1 and bool(of)
            assert (ends.get("failed") == "rejected:parts") == part, (seed, ends)             # a part never passes for the whole
            assert not part or "only a part" in ends["risks"][0]
            kinds_of_end.add("part of it" if part else "whole")
        kinds_of_end.add((type(d).__name__, max((t.wave for t in after), default=1) > 3))
    assert {("Freeze", True), ("Freeze", False), "part of it", "whole"} <= kinds_of_end


def _torn(t) -> bool:
    return bool(t.conflicts or (t.screen_metrics.get("gate") or {}).get("conflicts"))


# ---- a design and a plan, worked out with the person ----

def test_questions_follow_each_other_only_for_a_design():
    more = block(do="ask", design=True, questions=["Is this design right?"])
    talked = SwarmView("The second way", None, BOSS, (FLINT,), rounds=(RoundView("Plan a shop"), RoundView("Brainstorm a shop", questions=("For whom?",), design=True),
                                                                      RoundView("For bakers", questions=("Which way?",), design=True)))
    assert decide(v(route(more), swarm=talked)) == Stop("answered")
    d = decide(v(route(block(do="ask", questions=["And now?"])), swarm=talked))
    assert d.role == "route" and '"design": true' in d.again                                  # a plain one goes back as before
    d = decide(v(swarm=talked))
    assert "You are working out a design or a plan" in d.again and "- Which way?" in d.again and "Do not ask again now" not in d.again
    # all that was written since it began can be quoted, and what was before that cannot
    def build(words):
        return block(do="work", requirements=[{"id": 1, "words": words, "proof": "test", "expect": "x"}], agents=[{"name": "Flint", "requirements": [1], "task": "Do the plan"}])
    assert [decide(v(route(build(w)), swarm=talked)).role for w in ("brainstorm a shop", "for bakers", "the second way", "plan a shop")] == ["work"] * 3 + ["route"]


def test_who_writes_the_tests_reads_all_that_led_to_the_plan():
    talked = SwarmView("Yes, build it", None, BOSS, (FLINT,), rounds=(RoundView("Make a shop", questions=("For whom?",), design=True), RoundView("For bakers", questions=("So?",), design=True)))
    plan = block(do="work", requirements=[{"id": 1, "words": "make a shop", "proof": "test", "expect": "x"}], agents=[{"name": "Flint", "requirements": [1], "task": "Do it"}])
    busy = [RunningSession("work", 0, 1, agent=FLINT.id, attempt_id=uid(500), source="a")]
    d = decide(v(route(plan), running=busy, writer="", swarm=talked))
    assert d.role == "proof" and "Make a shop\n\nFor bakers\n\nYes, build it" in d.prompt


def test_the_work_starts_from_the_documents():
    def wrote(said, n=1):
        return replace(route(said, n), documents="docs")
    assert decide(v(wrote(work(("new", "x"))))).parent_digest == "docs" and decide(v(route(work(("new", "x"))))).parent_digest is None
    # a plan that goes back, or a turn that said nothing of use, does not lose them
    d = decide(v(wrote(block(do="work", requirements=[{"id": 1, "words": "not theirs"}], agents=[{"name": "new", "requirements": [1], "task": "x"}]))))
    assert (d.role, d.parent_digest) == ("route", "docs")
    # both parts have them already, so they come first when these are put together
    both = [s(2, lane=0, agent=FLINT.id, parent="docs"), s(3, lane=1, agent=OPAL.id, parent="docs")]
    d = decide(v(wrote(work(("Flint", "a"), ("Opal", "b"))), *both))
    assert isinstance(d, Merge) and d.patches == ("docs", "p2", "p3") and d.starts == (None, "docs", "docs")
    lost = replace(wrote(work(("new", "x"))), lost=True)
    assert decide(v(lost)).parent_digest is None
