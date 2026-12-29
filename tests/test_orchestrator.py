"""swarm.orchestrator: who does what in a round of a project's swarm (pure)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from swarm import strategies
from swarm.crew import Want, kinds
from swarm.orchestrator import CHECK, JOIN, ORCHESTRATED, REPAIR, read, with_conflicts, without_plan
from swarm.strategies import decide, default_max_sessions
from swarm.sources import build
from swarm.views import AgentView, BaselineRecord, Freeze, RoundView, RunningSession, Stop, SwarmView, Wait, WorkOrder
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
    kw.setdefault("max_sessions", default_max_sessions(ORCHESTRATED, 4))
    return view(*sessions, strategy=ORCHESTRATED, running=tuple(running), running_attempts=len(running),
                swarm=swarm or SwarmView("Make a shop", None, BOSS, (FLINT, OPAL)), **kw)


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


def test_a_second_agent_checks_if_the_orchestrator_wants_it():
    d = decide(v(CHECKED, s(2, said="Made it.")))
    assert (d.lane, d.parent_digest, d.other_than, d.agent) == (CHECK, "p2", "a", None) and "Made it." in d.prompt
    assert decide(v(CHECKED, s(2), s(3, wave=2, lane=CHECK))) == Freeze("p3")
    assert decide(v(CHECKED, s(2), s(3, None, patch=False, wave=2, lane=CHECK))) == Freeze("p2")       # nothing to change
    d = decide(v(CHECKED, s(2), s(3, RCOR, wave=2, lane=CHECK)))                                       # it broke it: it repairs it
    assert (d.lane, d.parent_digest) == (REPAIR, "p3")


# ---- several ----

THREE = route(work(("Flint", "one"), ("Opal", "two"), ("new", "three")))


def test_parts_are_done_at_the_same_time_and_put_together():
    orders, running = [], []
    while isinstance(d := decide(v(THREE, running=running)), WorkOrder):
        orders.append(d)
        running.append(RunningSession("work", d.lane, d.wave))
    assert d == Wait() and [(o.lane, o.agent, o.task) for o in orders] == [(0, FLINT.id, "one"), (1, OPAL.id, "two"), (2, None, "three")]
    assert sum(o.hold_micros for o in orders) <= 5 * USD and "- two" in orders[0].prompt and "- one" not in orders[0].prompt
    done = [s(2, lane=0, said="A"), s(3, RCOR, lane=1, said="B")]
    assert decide(v(THREE, *done, running=[RunningSession("work", 2, 1)])) == Wait()
    d = decide(v(THREE, *done, s(4, None, patch=False, lane=2, said="Nothing to do")))
    assert (d.join, d.wave, d.lane, d.parent_digest) == (("p2", "p3"), 2, JOIN, None)
    assert "{conflicts}" in d.prompt and "Nothing to do" in d.prompt and "Make a shop" in d.prompt
    assert "- a.py\n" in with_conflicts(d.prompt, ["a.py"]) and "<<<" not in with_conflicts(d.prompt, []) and "{conflicts}" not in with_conflicts(d.prompt, [])


def test_the_whole_is_the_result_and_never_a_part():
    parts = [s(2, lane=0), s(3, lane=1), s(4, lane=2)]
    assert decide(v(THREE, *parts, s(5, wave=2, lane=JOIN))) == Freeze("p5")
    d = decide(v(THREE, *parts, s(5, RCOR, wave=2, lane=JOIN, agent=uid(80))))
    assert (d.lane, d.parent_digest, d.agent) == (REPAIR, "p5", uid(80))
    assert decide(v(THREE, *parts, s(5, None, patch=False, lost=True, wave=2, lane=JOIN))).join == ("p2", "p3", "p4")
    lost = [s(n, None, patch=False, lost=True, wave=w, lane=JOIN) for n, w in ((5, 2), (6, 3))]
    assert decide(v(THREE, *parts, *lost)) == Stop("no_candidate")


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
    d = decide(v(swarm=swarm))
    assert "Made a.py." in d.again and "Flint does it." not in d.again and "The person to Opal: Second" in d.again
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
    assert (d.lane, d.want) == (CHECK, Want("claude", "", "low"))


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
    assert d.lane == JOIN and len(d.prompt.encode()) < 100_000


def test_a_model_the_login_may_not_use_ends_the_round_unless_others_made_something():
    no = s(2, None, patch=False, lost=True, ended_by="model_refused")
    assert decide(v(route(many(1)), no, swarm=swarm_with())) == Stop("model_refused")
    assert decide(v(replace(route(""), lost=True, ended_by="model_refused"), swarm=swarm_with())) == Stop("model_refused")
    assert decide(v(route(many(2)), no, s(3, lane=1), swarm=swarm_with())).lane == JOIN
    other = s(2, None, patch=False, lost=True, ended_by="model_unavailable")                  # the orchestrator's choice: with the usual one
    assert decide(v(route(many(1)), other, swarm=swarm_with())).lane == 0
