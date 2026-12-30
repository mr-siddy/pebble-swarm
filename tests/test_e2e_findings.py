"""The project's log end to end: swarmd, the real CLIs in their containers with the real `swarm-note` and `swarm-find`, the fake model,
and the real judge's container that runs the commands of notes again."""
from __future__ import annotations

import pytest

from tests.swarmd_stack import e2e_db, fake_stack, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import FIRST, NEXT, Swarm, work
from tests.test_e2e_talk import BUSY

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_what_one_finds_out_is_known_to_the_next(swarmd, fake_stack, tmp_path, cli):  # noqa: F811
    folder = tmp_path / "chess"
    folder.mkdir()
    (folder / "engine.py").write_text("SLOW = True\n")
    s = Swarm(swarmd, fake_stack, folder, (cli, "main"))

    # two at work: what Flint finds to fail in Opal's file is told to Opal, who can look it up
    s.routes("Make it quick", "Two do it.", **work(("new", "The board"), ("new", "Change engine.py")))
    s.does(FIRST + "The board", "echo 1 > board.py", "echo 'import engine; assert not engine.SLOW' > quick.py",
           "swarm-note 'Asking twice per move is slow' --failed --files engine.py --ran 'cd /work/repo && python3 quick.py' > noted.txt",
           "swarm-note 'The board can be loaded' --files board.py --ran 'python3 -c \"import board\"'",
           "swarm-note 'It ends well' --files board.py --ran 'exit 3'", "swarm-find nothing-like-it > found.txt; cat noted.txt found.txt", says="Board done.")
    s.does(FIRST + "Change engine.py", *BUSY, says="Heard nothing.")
    s.does("Other agents of your swarm found that something does not work", "swarm-find twice --files engine.py > heard.txt",
           "echo x >> /work/log/findings.json || echo locked >> heard.txt", "echo '# later' >> engine.py", says="Engine done.")
    s.does("make one whole of it", "echo 1 > whole.py", says="A whole.")
    d = s.end(s.say("Make it quick")["job_id"])
    assert s.file(d, "noted.txt").startswith("Noted as failed. After your turn")
    heard = s.file(d, "heard.txt")
    assert " failed" in heard and ", Flint:\n  > Asking twice per move is slow\n  > Files: engine.py" in heard and heard.endswith("locked\n"), heard
    assert [(f["by"], f["text"]) for f in d["findings"]] == [("Flint", t) for t in ("Asking twice per move is slow", "The board can be loaded", "It ends well")]

    # code runs the commands again, also after the round
    def tried():
        noted = s.look("Flint")["turns"][0]["noted"]
        return [n["label"] for n in noted] if sum(n["label"] == "proven" for n in noted) == 2 else None
    assert s.until(tried) == ["proven", "proven", "unproven"]
    shown = {f["text"]: f["evidence"] for f in s.http.get(f"/jobs/{d['job_id']}/detail").json()["findings"]}
    assert "it ended with 1: AssertionError" in shown["Asking twice per move is slow"] and "it ended with 3" in s.until(
        lambda: next((f["evidence"] for f in s.http.get(f"/jobs/{d['job_id']}/detail").json()["findings"] if "Run again" in f["evidence"] and f["text"] == "It ends well"), None))

    # the next round: who gets that file has it in the prompt, and the engine has changed since
    s.routes("Go on", "Opal goes on.", **work(("Opal", "Look at the rest")))
    s.does(NEXT + "Look at the rest", "swarm-find board > found2.txt", says="Fine.")
    d = s.end(s.say("Go on")["job_id"])
    found = s.file(d, "found2.txt")
    assert "proven, Flint:\n  > The board can be loaded" in found and "Run again by code" in found, found
    asked = [q["body"] for q in fake_stack.requests() if "Look at the rest" in q["body"] and "Your next task" in q["body"]]
    assert asked and all("From that log: what agents found not to work" in q and "Shown by: cd /work/repo" in q and "have changed since" in q for q in asked)
    boss = [q["body"] for q in fake_stack.requests() if "The person writes now" in q["body"] and "Go on" in q["body"] and "The board can be loaded" in q["body"]]
    assert boss and not any("It ends well" in q for q in boss)
