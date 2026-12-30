"""swarm.orchestrator: who does what in a round of a project's swarm (pure)."""
from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import timedelta

import pytest

from swarm import strategies
from swarm.crew import Want, kinds
from swarm.orchestrator import CHECK, JOIN, ORCHESTRATED, REPAIR, held, proofs, read, whole, with_conflicts, without_plan
from swarm.strategies import decide, default_max_sessions
from swarm.sources import build
from swarm.views import AgentView, BaselineRecord, Freeze, ProofView, RoundView, RunningSession, Stop, SwarmView, Wait, WorkOrder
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
    d = decide(v(CHECKED, s(2, said="Made it.", agent=FLINT.id)))
    assert (d.lane, d.parent_digest, d.other_than, d.agent) == (CHECK, "p2", "a", OPAL.id) and "Made it." in d.prompt
    assert "Made it." in d.again and "Make a shop" in d.again and "remember" in d.again and len(d.again) < len(d.prompt)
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
    assert sum(o.hold_micros for o in orders) <= 5 * USD and "- Opal: two" in orders[0].prompt and ": one\n" not in orders[0].prompt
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


# ---- agents are used again ----

RUBY = AgentView(uid(73), "Ruby", "claude", True, "claude")


def checker(*agents, maker=FLINT.id, want=True, source="claude", more=(), **kw):
    """Who checks what `maker` made on `source`."""
    r = route(block(do="work", agents=[{"name": "Flint", "task": "x"}], check=want))
    d = decide(v(r, s(2, agent=maker, source=source), *more, swarm=replace(swarm_with(), agents=tuple(agents)), **kw))
    assert d.lane == CHECK
    return d.agent


def test_who_checks_is_there_already_and_never_its_maker():
    flint, opal = replace(FLINT, on="claude"), replace(OPAL, on="codex")
    assert checker(flint) is None
    assert checker(flint, RUBY) == RUBY.id
    assert checker(flint, RUBY, opal) == opal.id                                       # another kind is better, ...
    assert checker(flint, RUBY, replace(opal, full=80)) == RUBY.id                       # ... if it has room
    assert checker(flint, replace(RUBY, full=79), replace(RUBY, id=uid(74), name="Jade", full=5)) == uid(74)
    assert checker(flint, replace(RUBY, goes_on=False)) is None and checker(flint, replace(RUBY, full=95)) is None
    assert checker(flint, replace(RUBY, on="")) is None                                  # its login is not one of this round's
    # one that is answering another agent comes last, and is waited for rather than that a new one comes
    answers = [RunningSession("reply", agent=opal.id)]
    assert checker(flint, RUBY, opal, running=answers) == RUBY.id
    alone = replace(swarm_with(), agents=(flint, opal))
    assert decide(v(CHECKED, s(2, agent=FLINT.id, source="claude"), swarm=alone, running=answers)) == Wait()
    assert decide(v(CHECKED, s(2, agent=FLINT.id, source="claude"), swarm=alone)).agent == opal.id
    # a repair is made, too
    fixed = decide(v(CHECKED, s(2, RCOR, agent=FLINT.id), s(3, wave=2, agent=opal.id), swarm=replace(swarm_with(), agents=(flint, opal))))
    assert (fixed.lane, fixed.agent) == (CHECK, None)


def test_the_kind_that_is_asked_for_checks():
    flint, opal = replace(FLINT, on="claude"), replace(OPAL, on="codex")
    assert checker(flint, RUBY, opal, want={"on": "claude"}) == RUBY.id
    assert checker(flint, RUBY, want={"on": "codex"}) is None


def test_a_paid_agent_does_not_check_what_a_plan_made_unless_it_is_asked_for():
    of = kinds([build(kind="subscription", agent="claude", model="claude-sonnet-5-5"), build(kind="api", agent="codex", model="gpt-6.2-sol", name="paid")])
    paid = replace(OPAL, on="paid")
    for want, who in ((True, None), ({"on": "paid"}, paid.id)):
        d = decide(v(route(block(do="work", agents=[{"name": "Flint", "task": "x"}], check=want)), s(2, agent=FLINT.id, source="claude"),
                     swarm=SwarmView("Make a shop", None, BOSS, (FLINT, paid), kinds=of)))
        assert (d.lane, d.agent) == (CHECK, who)


def test_the_checker_stays_the_same_after_a_loss():
    flint, opal = replace(FLINT, on="claude"), replace(OPAL, on="codex")
    lost = s(3, None, patch=False, lost=True, wave=2, lane=CHECK, agent=RUBY.id)
    assert checker(flint, RUBY, opal, more=[lost]) == RUBY.id
    assert checker(flint, opal, more=[replace(lost, agent=uid(90))]) == uid(90)             # one that was new
    assert checker(flint, opal, waiting=frozenset({(2, CHECK)})) is None                  # its login is busy: a new one need not wait for it


def test_who_puts_the_parts_together_made_none_of_them():
    done = [s(2, lane=0, agent=FLINT.id), s(3, lane=1, agent=OPAL.id), s(4, lane=2, agent=uid(80))]
    d = decide(v(THREE, *done))
    assert (d.lane, d.agent) == (JOIN, None)
    d = decide(v(THREE, *done, swarm=SwarmView("Make a shop", None, BOSS, (FLINT, OPAL, RUBY))))
    assert (d.lane, d.agent) == (JOIN, RUBY.id) and "{conflicts}" in d.again and "remember" in d.again and "- Opal: two" in d.again
    assert "Now there are Flint, Opal" in d.again and "Ruby" not in d.again.split("Now there are ")[1].split(".")[0]      # not itself
    assert decide(v(THREE, *done, swarm=SwarmView("Make a shop", None, BOSS, (FLINT, OPAL, RUBY)), running=[RunningSession("reply", agent=RUBY.id)])) == Wait()
    done[1] = s(3, None, patch=False, lane=1, agent=OPAL.id)                             # it only looked
    assert decide(v(THREE, *done)).agent == OPAL.id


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
    # the last one has it all, but the whole is still put together and looked at once more, with each change once
    d = decide(v(CHAIN, s(2), s(3, lane=1, parent="p2")))
    assert (d.lane, d.wave, d.join, d.starts) == (JOIN, 2, ("p2", "p3"), (None, "p2"))
    # without money for that, the last one is the result, because all is in it
    assert decide(v(CHAIN, s(2), s(3, lane=1, parent="p2"), committed_micros=5 * USD)) == Freeze("p3")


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
    assert (d.join, d.starts) == (("p2", "p3", "p4"), (None, None, "joined"))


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
    """Plans of up to five parts that wait for each other, with turns that end in any way and in any order."""
    from swarm import plans
    for seed in range(400):
        x = random.Random(seed)
        some = [{"part": f"p{n}", "name": x.choice(["new", "Flint", "Opal"]), "area": [f"d{n}/**"], "after": [f"p{m}" for m in range(n) if x.random() < 0.4]}
                for n in range(x.randint(1, 5))]
        x.shuffle(some)
        plan = plans.read(parts(*some), (FLINT, OPAL))
        assert plans.problems(plan, "Make a shop", (FLINT, OPAL)) == ()
        done, running, n, tried = [route(parts(*some, requirements=WISH))], [], 1, None
        for _ in range(200):
            now = v(*done, running=[RunningSession(o.role, o.lane, o.wave, agent=o.agent) for _, o in running], swarm=TWO, writer="", proof=tried)
            if proofs(now, 120, 1) is None:
                now = held(now, {t.patch_digest for t in done if whole(now, t) and t.screen_verdict == PASS})
            d = decide(now)
            if isinstance(d, WorkOrder):
                n += 1
                if d.role == "work" and d.wave == 1 and not d.brief.startswith("repair"):
                    need = plans.before(plan.parts)[d.lane]
                    assert not any(o.role == "work" and o.wave == 1 and o.lane in need for _, o in running) and need <= {t.lane for t in done if t.role == "work"}
                    assert len(d.join) == len(d.starts) and (d.join or d.parent_digest or not any(t.patch_digest for t in done if t.role == "work" and t.lane in need))
                for i, start in enumerate(d.starts):              # what one began with is there before it
                    assert start is None or start in d.join[:i] or start.startswith("joined")
                running.append((n, d))
            elif isinstance(d, Wait):
                assert running, (seed, some)
                k, o = running.pop(x.randrange(len(running)))
                if o.role == "proof":
                    left = x.choice(["d", "d", None])
                    done.append(replace(s(k, None, patch=False, lost=x.random() < 0.3), role="proof", proof_digest=left and f"{left}{k}"))
                    if left and not done[-1].lost:
                        tried = ProofView(f"{left}{k}", {1: "ready"}, {1: "no"} if x.random() < 0.5 else {})
                    continue
                how = x.choice(["pass", "pass", "wrong", "wrong", "lost", "empty"])
                done.append(s(k, None if how in ("lost", "empty") else PASS if how == "pass" else RCOR, lane=o.lane, wave=o.wave, agent=o.agent or uid(100 + k),
                              patch=how in ("pass", "wrong"), lost=how == "lost", parent=o.parent_digest or (f"joined{k}" if o.join else None)))
            else:
                break
        assert isinstance(d, (Freeze, Stop)) and all(o.role == "proof" for _, o in running), (seed, d)       # who writes tests is then stopped
