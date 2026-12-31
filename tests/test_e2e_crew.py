"""A crew of two that the person named: swarmd, the real CLIs in their containers, the fake model, the real grader. One builds and
one writes the hidden test."""
from __future__ import annotations

import pytest

from tests.swarmd_stack import e2e_db, fake_stack, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import FIRST, ROUTE, Swarm, plan, team

pytestmark = pytest.mark.docker

ASKED = "Write shop.py that prints 3"
TEST = "def test_it(run):\n    r = run('python3', 'shop.py')\n    assert r.returncode == 0 and r.stdout.strip() == '3'\n"


def test_one_builds_and_one_tests(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"), ("codex", "second"))
    s.cases.insert(0, {"when": ROUTE + ASKED, "turns": plan("Big Jade writes it.", do="work", requirements=[{"id": 1, "words": ASKED, "proof": "test", "expect": "3"}],
                                                            agents=[{"name": "big jade", "requirements": [1], "task": "Do shop.py"}])})
    s.does(FIRST + "Do shop.py", "echo 'print(3)' > shop.py", says="Made it.")
    s.cli = "codex"
    s.does("You write tests for what a person asked for", f"cat > .proof/test_r1.py <<'END'\n{TEST}END", says="One test.")
    s.fake.script(cases=s.cases)
    crew = [{"name": "Big Jade", "about": "Changes code", "instructions": "Keep changes small.", "kind": "main"},
            {"name": "Cobalt", "about": "Writes hard tests", "instructions": "Think of empty input.", "kind": "second", "tests": True}]
    r = s.http.post("/chats", json={"id": s.id, "text": ASKED, "folder": str(folder), "cap_usd": "6", "crew": crew})
    assert r.status_code == 200, r.text
    d = s.end(r.json()["job_id"])
    assert sorted((a["name"], a["role"], a["source"], a["state"]) for a in team(d) if a["role"] != "route") == [
        ("Big Jade", "work", "main", "succeeded"), ("Cobalt", "proof", "second", "succeeded")]
    assert d["card"]["tag"] == "proven" and [q["state"] for q in d["card"]["requirements"]] == ["proven"] and s.file(d, "shop.py") == "print(3)\n"
    assert d["talk"] == [] and {n for n in s.agents()} == {"Orchestrator", "Big Jade", "Cobalt"}
    asked = {who: [q["body"] for q in fake_stack.requests() if f"You are {who}. This is how you are to work" in q["body"]] for who in ("Big Jade", "Cobalt")}
    assert all("> Keep changes small." in q and "test_it" not in q and "empty input" not in q for q in asked["Big Jade"]) and asked["Big Jade"]
    assert all("> Think of empty input." in q and "Do shop.py" not in q for q in asked["Cobalt"]) and asked["Cobalt"]
    assert "test_it" not in str(d) and any("Cobalt (second)" in q["body"] for q in fake_stack.requests())
