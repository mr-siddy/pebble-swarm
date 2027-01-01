"""swarm.plans: what a plan of the orchestrator can say, and what code finds wrong with it (pure)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from swarm import prompts
from swarm.crew import Want
from swarm.plans import Interface, Requirement, alone, before, is_quote, problems, questions, read, whole, without_plan
from tests.test_orchestrator import FLINT, OPAL, block

MESSAGE = "Show the likely moves, and make it pretty. The clock must keep working!"
WISHES = [{"id": 1, "words": "show the likely moves", "proof": "test", "expect": "three moves"}, {"id": 2, "words": "make it pretty", "proof": "look"},
          {"id": 3, "words": "the clock must keep working", "proof": "keeps"}]
AGREED = [{"name": "predictions", "between": ["engine", "Opal"], "spec": "GET /api\nreturns [{move}]"}]
PARTS = [{"part": "engine", "name": "Flint", "area": ["./chess/**", "/work/repo/tests/", "../else/**"], "requirements": [1, 3], "task": "a"},
         {"part": "board", "name": "Opal", "area": "web/**", "requirements": ["2"], "after": ["engine"], "task": "b"}]
TEAM = (FLINT, OPAL)


def full(**kw):
    return read(block(**{"do": "work", "requirements": WISHES, "assumed": ["three moves", " "], "interfaces": AGREED, "agents": PARTS,
                         "start": {"command": "python3 -m chess 8000", "url": "http://localhost:8000"}, **kw}), TEAM)


def wrong(message=MESSAGE, **kw) -> str:
    return "\n".join(problems(full(**kw), message, TEAM))


def test_reading_all_of_it():
    plan = full()
    assert plan.requirements == (Requirement(1, "show the likely moves", "test", "three moves"), Requirement(2, "make it pretty"),
                                 Requirement(3, "the clock must keep working", "keeps"))
    assert plan.assumed == ("three moves",) and (plan.start, plan.url) == ("python3 -m chess 8000", "http://localhost:8000")
    assert plan.interfaces == (Interface("predictions", ("engine", "board"), "GET /api\nreturns [{move}]"),)        # by the agent's name, too
    a, b = plan.parts
    assert (a.label, a.area, a.requirements, a.after) == ("engine", ("chess/**", "tests"), (1, 3), ())
    assert (b.label, b.area, b.requirements, b.after) == ("board", ("web/**",), (2,), (0,))
    assert problems(plan, MESSAGE, TEAM) == ()


def test_a_plan_of_the_version_before():
    plan = read(block(do="work", agents=[{"name": "Flint", "task": "a"}, {"name": "new", "task": "b"}]), TEAM)
    assert problems(plan, MESSAGE, TEAM) == () and plan.requirements == plan.interfaces == () and [p.label for p in plan.parts] == ["Flint", "2"]
    plan = whole(plan, MESSAGE)
    assert plan.requirements == (Requirement(1, MESSAGE, "look"),) and all(p.requirements == (1,) for p in plan.parts)
    assert problems(plan, MESSAGE, TEAM) == ()
    assert problems(read(block(do="compete", task="x"), TEAM), MESSAGE, TEAM) == () and whole(read(block(do="answer"), ()), "x").requirements == ()


def test_one_agent_has_all_of_it():
    assert full(agents=[{"name": "new", "task": "a"}]).parts[0].requirements == (1, 2, 3)
    assert [p.requirements for p in full(do="compete", task="x").parts] == [(1, 2, 3)] * 2


@pytest.mark.parametrize("junk", [{"requirements": "all"}, {"requirements": [None, 4, {"id": 10**12, "words": "a\x00\ud800b"}]}, {"interfaces": "x"}, {"interfaces": [{}, 3]},
                                  {"assumed": {"a": 1}}, {"start": ["x"]}, {"start": "make run"}, {"agents": [{"task": "a", "area": [None, 3], "after": {}, "requirements": [True, "x"]}]}])
def test_junk_is_left_out(junk):
    plan = full(**junk)
    assert plan is not None and all(0 < r.id < 1000 for r in plan.requirements)
    json.dumps([r.words for r in plan.requirements], ensure_ascii=False).encode()
    problems(plan, MESSAGE, TEAM)


# ---- questions ----

def test_questions():
    said = block(do="ask", questions=["Which\n colour?", "", 3, "For whom?", "By when?", "And why?"])
    plan = read(said, TEAM)
    assert (plan.do, plan.questions, plan.parts) == ("ask", ("Which colour?", "For whom?", "By when?"), ())
    assert without_plan(said) == "Some words.\n\n1. Which colour?\n2. For whom?\n3. By when?" and questions(said) == plan.questions
    assert without_plan(block(do="ask", questions=["Some words?"])) == "Some words."           # it said so already
    only = '```swarm\n{"do": "ask", "questions": "Which colour?"}\n```'
    assert without_plan(only) == "Which colour?" and read(block(do="ask", questions=[" "]), ()) is None and questions(block(do="answer")) == ()


# ---- what is wrong ----

@pytest.mark.parametrize("words, there", [
    ("show the likely moves", True), ("SHOW the  likely moves.", True), ("Show ... moves", True), ("the clock … working!", True), ("moves ... show", False),
    ("show likely moves", False), ("show the best moves", False), ("", False), ("...", False), ("!", True), ("?", False), ("make it pretty. The clock", True)])
def test_the_words_are_the_persons(words, there):
    assert is_quote(words, MESSAGE) is there


def test_words_in_any_script():
    assert is_quote("मेरा नाम", "यह मेरा  नाम है") and is_quote("プレイ", "ﾌﾟﾚｲする") and is_quote("STRASSE", "die Straße") and not is_quote("कि", "का")


@pytest.mark.parametrize("kw, reason", [
    ({"requirements": [*WISHES, {"id": 4, "words": "add a login"}]}, 'The words of requirement 4 are not in what the person wrote: "add a login"'),
    ({"requirements": [*WISHES, {"id": 4, "words": "pretty"}]}, 'No part has requirement 4, "pretty"'),
    ({"requirements": [*WISHES, WISHES[0]]}, "Several requirements have the number 1."),
    ({"requirements": WISHES[:2]}, 'The part "engine" has a requirement that is not in the list.'),
    ({"agents": [PARTS[0], {**PARTS[1], "area": ["**/*.py"]}]}, 'The areas of "engine" and "board" have files in common: "chess/**" and "**/*.py"'),
    ({"agents": [{**PARTS[0], "after": ["board"]}, PARTS[1]]}, "each waits for the other: engine, board"),
    ({"agents": [{**PARTS[0], "after": ["engine"]}, PARTS[1]]}, "each waits for the other: engine."),
    ({"agents": [PARTS[0], {**PARTS[1], "part": "Engine", "after": []}]}, 'Several parts are called "engine".'),
    ({"agents": [PARTS[0], {**PARTS[1], "after": ["engine", "clock"]}]}, 'The part "board" waits for "clock", and no part is called so.'),
    ({"interfaces": []}, '"board" waits for "engine", but no interface says what they agree on.'),
    ({"interfaces": [{**AGREED[0], "between": ["engine", "clock"]}]}, 'The interface "predictions" is for "clock", and no part is called so.'),
])
def test_why_a_plan_goes_back(kw, reason):
    assert reason in wrong(**kw)


def test_an_agent_without_a_part():
    said = block(do="work", agents=[{"name": "Flint", "after": ["Opal"], "task": "a"}])
    assert problems(read(said, TEAM), "x", TEAM) == ('The part "Flint" waits for "Opal", an agent that has no part in this plan.',)


def test_all_that_comes_before():
    parts = read(block(do="work", agents=[{"part": "c", "after": ["b"], "task": "x"}, {"part": "b", "after": "a", "task": "x"}, {"part": "a", "task": "x"}]), ()).parts
    assert before(parts) == [{1, 2}, {2}, set()]


# ---- for a small model ----

def test_all_for_one():
    plan = alone(full(check={"on": "codex"}))
    [p] = plan.parts
    assert (p.agent, p.given, p.task, p.area, p.requirements, p.after) == (FLINT, (OPAL,), "a\n\nb", ("chess/**", "tests", "web/**"), (1, 2, 3), ())
    assert not plan.check and plan.checker == Want() and problems(plan, MESSAGE, TEAM) == ()
    one = alone(read(block(do="compete", task="x"), ()))
    assert one.do == "work" and [p.task for p in one.parts] == ["x"] and alone(read(block(do="answer"), ())).do == "answer"


def test_no_example_with_one_agent_asks_for_a_checker():
    """Models copy the examples, and a small change is not worth one."""
    examples = [json.loads(x) for x in re.findall(r"```swarm\n(.*?)\n```", Path(prompts.__file__).read_text(), re.S)]
    single = [e for e in examples if e["do"] == "work" and len(e["agents"]) == 1]
    assert single and not any(e.get("check") for e in single)


def test_a_start_that_the_orchestrator_says_itself_is_an_answer():
    """The block with the command alone is no plan: the rules have to ask for both."""
    command = "Start it like this:\n```run\npython3 -m app 8000\nhttp://localhost:8000\n```"
    both = command + '\n```swarm\n{"do": "answer"}\n```'
    assert read(command, ()) is None and read(both, ()).do == "answer" and without_plan(both) == command
    only_a_start = prompts.ROUTE_RULES.split("2. **Only a start.**")[1].split("3. **A question")[0]
    assert '{"do": "answer"}' in only_a_start and "must end with" not in only_a_start


def test_the_document_says_what_the_orchestrator_is_told():
    text = (Path(__file__).parents[1] / "docs" / "orchestrator-instructions.md").read_text()
    told = [x.strip() for x in re.findall(r"^````text\n(.*?)^````$", text, re.M | re.S)[:4]]
    assert told == [x.strip() for x in (prompts.ROUTE, prompts.ROUTE_RULES, prompts._CREW, prompts.WISHES)]
