"""The orchestrator's skills in the real CLIs: both show them to the model, and a design and a plan reach the project and those who build."""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.swarmd_stack import e2e_db, fake_stack, job_checks, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import CHECKS, FIRST, ROUTE, Swarm, checked, plan, team
from tests.test_skills import PLAN, SPEC

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_a_design_then_a_plan_then_the_work(swarmd, fake_stack, tmp_path, cli):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, (cli, "main"))

    def writes(message, path, says, **block):
        s.does(ROUTE + message, f"mkdir -p $(dirname {path}); echo '# {says}' > {path}; echo no > not_kept.py", says=plan(says, **block)[0]["text"])
    s.routes("Brainstorm a shop", "There are two ways.", do="ask", design=True, questions=["Which one?"])
    d = s.end(s.say("Brainstorm a shop")["job_id"], "no_candidate")
    assert (d["questions"], d["documents"]) == (["Which one?"], None)
    first = next(q["body"] for q in fake_stack.requests() if "Brainstorm a shop" in q["body"])
    assert "superpowers:brainstorming" in first and "superpowers:writing-plans" in first              # the CLI found them: our own text does not call them that
    assert "If you think there is even a 1% chance" not in first

    # it may ask again, and what it wrote is kept, and nothing else
    writes("The first", SPEC, "The design", do="ask", design=True, questions=["Is it right?"])
    d = s.end(s.say("The first")["job_id"], "no_candidate")
    assert d["reason"] == "answered" and d["documents"]["paths"] == [SPEC] and len(team(d)) == 1
    s.does(ROUTE + "Yes, plan it", f"mkdir -p docs/superpowers/plans; cat {SPEC} > {PLAN}; echo '# The plan' >> {PLAN}",
           says=plan("It is written.", do="ask", design=True, questions=["Shall they start?"])[0]["text"])
    d = s.end(s.say("Yes, plan it")["job_id"], "no_candidate")
    assert d["documents"]["paths"] == [PLAN]
    kept = s.http.get(f"/chats/{s.id}/documents").json()
    assert {x["path"]: [v["why"] for v in x["versions"]] for x in kept["documents"]} == {SPEC: ["The first"], PLAN: ["Yes, plan it"]}
    assert (Path(kept["folder"]) / "plans" / PLAN.rsplit("/", 1)[1]).read_text() == "# The design\n# The plan\n"

    # those who build find both
    good = {"do": "work", "requirements": [{"id": 1, "words": "a shop", "proof": "look"}], "agents": [{"name": "new", "task": f"Do task 1 of {PLAN}", "requirements": [1]}]}
    s.routes("Start", "Flint builds it.", **good)
    s.does(FIRST + "Do task 1", f"cat {PLAN} > shop.txt", says="Built.")
    s.does(CHECKS, "true", says=checked())
    d = s.end(s.say("Start")["job_id"])
    assert s.file(d, "shop.txt") == "# The design\n# The plan\n" and d["documents"] is None and "not_kept" not in str(d["evidence"])


def test_documents_and_work_in_one_round(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    both = {"do": "work", "requirements": [{"id": 1, "words": "a shop", "proof": "look"}],
            "agents": [{"part": "a", "name": "new", "area": ["a.txt"], "requirements": [1], "task": "Write a"}, {"part": "b", "name": "new", "area": ["b.txt"], "requirements": [1], "task": "Write b"}]}
    s.does(ROUTE + "Plan a shop and build it", f"mkdir -p docs/superpowers/plans; echo '# The plan' > {PLAN}", says=plan("Two build it.", **both)[0]["text"])
    s.does(FIRST + "Write a", f"cat {PLAN} > a.txt", says="A.")
    s.does(FIRST + "Write b", f"cat {PLAN} > b.txt", says="B.")
    s.does(CHECKS, "true", says=checked())
    d = s.end(s.say("Plan a shop and build it, do not ask")["job_id"])
    assert [s.file(d, f) for f in (PLAN, "a.txt", "b.txt")] == ["# The plan\n"] * 3 and d["card"]["changed"]["files"] == 3


def test_the_orchestrator_can_read_a_design_that_was_taken_out(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    ask = plan("Is it right?", do="ask", design=True, questions=["So?"])[0]["text"]
    s.does(ROUTE + "Design a shop", f"mkdir -p docs/superpowers/specs; echo '# The design' > {SPEC}", says=ask)
    job = s.say("Design a shop")["job_id"]
    s.end(job, "no_candidate")
    assert s.http.post(f"/chats/{s.id}/folder", json={"applied": [], "undone": [job]}).status_code == 200
    s.does(ROUTE + "Take it after all", f"mkdir -p docs/superpowers/plans; test ! -e {SPEC} && cat /home/runner/superpowers/kept/specs/{SPEC.rsplit('/', 1)[1]} > {PLAN}", says=ask)
    d = s.end(s.say("Take it after all")["job_id"], "no_candidate")
    assert d["documents"]["paths"] == [PLAN]
    assert "+# The design" in s.http.get(f"/jobs/{d['job_id']}/patches/{d['documents']['digest']}").text
