"""Agents of a swarm write to each other: swarmd, the real CLIs in their containers with the real `swarm-say`, the fake model."""
from __future__ import annotations

import pytest

from tests.swarmd_stack import e2e_db, fake_stack, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import FIRST, NEXT, Swarm, team, work

pytestmark = pytest.mark.docker

BUSY = ["sleep 1"] * 90                 # it works on, one short command after the other, until it is told something


def said(s, d) -> list[tuple]:
    names = {a["id"]: a["name"] for a in team(d)}
    return [(names[m["from"]], names[m["to"]], m["text"]) for m in d["messages"] if m["kind"] == "say"]


@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_agents_write_to_each_other_and_wake_an_earlier_one(swarmd, fake_stack, tmp_path, cli):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, (cli, "main"))

    # two at work: Flint asks Opal, and Opal answers
    s.routes("Make a shop", "Two do it.", **work(("new", "The front"), ("new", "The back")))
    s.does(FIRST + "The front", "swarm-say Opal \"which name?\" > told.txt", *BUSY, says="Never heard of it.")
    s.does(FIRST + "The back", *BUSY, says="Nobody asked.")
    s.does("Flint, another agent of your swarm, writes to you:", "swarm-say flint 'total, in $cents' && echo 1 > back.py", says="Back done.")
    s.does("Opal, another agent of your swarm, answers what you wrote", "echo 1 > front.py", says="Front done.")
    s.does("make one whole of it", "echo 1 > whole.py", says="A whole shop.")
    d = s.end(s.say("Make a shop")["job_id"])
    assert said(s, d) == [("Flint", "Opal", "which name?"), ("Opal", "Flint", "total, in $cents")]
    assert s.file(d, "told.txt").startswith("Sent to Opal.") and (s.file(d, "front.py"), s.file(d, "back.py")) == ("1\n", "1\n")
    assert [a["role"] for a in team(d)] == ["route", "work", "work", "work"]
    told = [q["body"] for q in fake_stack.requests() if "swarm-say NAME" in q["body"]]
    assert any("- Opal: The back" in q for q in told) and any("- Flint: The front" in q for q in told)      # whoever started first
    [turn] = s.look("Flint")["turns"]
    assert [(m["way"], m["name"], m["text"]) for m in turn["said"]] == [("to", "Opal", "which name?"), ("from", "Opal", "total, in $cents")]

    # Opal does not work any more, and is woken; what it changes then is thrown away
    s.routes("Add tax", "Flint goes on.", **work(("Flint", "Add the tax")))
    s.does(NEXT + "Add the tax", "swarm-say Opal 'why cents?'", *BUSY, says="Never heard of it.")
    s.does("> why cents?", "echo 1 > thrown_away.py; swarm-say Flint no > refused.txt; cat refused.txt", says="Floats round badly.")
    s.does("Opal, another agent of your swarm, answers what you wrote", "echo 1 > tax.py", says="Tax added.")
    d = s.end(s.say("Add tax")["job_id"])
    assert said(s, d) == [("Flint", "Opal", "why cents?"), ("Opal", "Flint", "Floats round badly.")]
    assert [(a["name"], a["role"]) for a in team(d)] == [("Orchestrator", "route"), ("Flint", "work"), ("Opal", "reply")]
    woken = team(d)[-1]
    assert woken["patch_digest"] is None and woken["summary"] == "Floats round badly." and team(d)[1]["summary"] == "Tax added."
    files = s.http.get(f"/jobs/{d['job_id']}/patches/{d['frozen_digest']}").text
    assert "tax.py" in files and "thrown_away" not in files
    asked = [q["body"] for q in fake_stack.requests() if "> why cents?" in q["body"] and "Only answer Flint" in q["body"]]
    assert asked and "The back" in asked[-1]                                  # it remembers what it did
    opal = s.look("Opal")
    assert len(opal["turns"]) == 2 and any("You are answering Flint now" in x["output"] for x in opal["turns"][-1]["steps"])
    assert s.agents()["Opal"]["role"] == "work"
