"""A project's swarm end to end: swarmd, the real Claude Code and Codex in their containers, the fake model, the real grader.

The orchestrator routes, agents keep their conversations from one container to the next, and what a person writes to an
agent reaches it while it works."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from tests.swarmd_stack import e2e_db, fake_stack, job_checks, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_tui_attach import png

pytestmark = pytest.mark.docker

ROUTE, FIRST, NEXT, DIRECT, TOLD = ("The person writes now:\n\n", "Your task, from the swarm's orchestrator:\n\n", "Your next task, from the orchestrator:\n\n",
                                    "The person writes to you:\n\n", "The person writes to you while you work:\n\n")

CHECKS, WHOLE = "You check what a swarm of coding agents made", "The parts of all agents are put together now"

ROUTE_JSON = json.dumps(ROUTE)[1:-1]


def plan(says: str, **block) -> list[dict]:
    return [{"text": f"{says}\n\n```swarm\n{json.dumps(block)}\n```", "input_tokens": 300, "output_tokens": 30}]


def work(*agents) -> dict:
    return {"do": "work", "agents": [{"name": n, "task": t} for n, t in agents]}


def checked(*risks, says="I looked at it.") -> str:
    return f"{says}\n\n```check\n{json.dumps({'risks': risks, 'proof_wrong': []})}\n```"


def team(d) -> list[dict]:
    return [a for a in d["attempts"] if a["kind"] == "explore"]


class Swarm:
    def __init__(self, swarmd, fake, folder, *sources):  # noqa: F811
        self.d, self.fake = swarmd, fake
        swarmd.start()
        self.http = httpx.Client(base_url=swarmd.api, headers=swarmd.headers, timeout=30)
        for cli, name in sources:
            assert self.http.post("/sources", json={"kind": "api", "agent": cli, "name": name}).status_code == 200
        self.cli, self.folder, self.id, self.cases = sources[0][0], folder, str(uuid4()), []

    def does(self, when, *commands, says=""):
        """What an agent does when it is told `when`: run these commands, then say this."""
        name, key = ("Bash", "command") if self.cli == "claude" else ("exec_command", "cmd")
        self.cases.insert(0, {"when": when, "turns": [
            *({"tool_calls": [{"name": name, "input": {key: c, **({"description": "Work"} if name == "Bash" else {})}}], "input_tokens": 100, "output_tokens": 10}
              for c in commands), {"text": says, "input_tokens": 200, "output_tokens": 20}]})

    def routes(self, message, says, **block):
        self.cases.insert(0, {"when": ROUTE + message, "turns": plan(says, **block)})

    def say(self, text, to=None, files=()) -> dict:
        self.fake.script(cases=self.cases)
        r = self.http.post("/chats", json={"id": self.id, "text": text, "folder": str(self.folder), "cap_usd": "3", "to": to,
                                           "message_id": str(uuid4()), "files": list(files)})
        assert r.status_code == 200, r.text
        return r.json()

    def end(self, job, outcome="accepted") -> dict:
        s = self.d.wait_closed(job, 150)
        assert s["outcome"] == outcome, self.d.dump(job)
        job_checks(self.d.database_url, job, self.d.home)
        return self.http.get(f"/jobs/{job}/detail").json()

    def agents(self) -> dict[str, dict]:
        [w] = self.http.get("/world").json()["swarms"]
        return {a["name"]: a for a in w["agents"]}

    def look(self, name) -> dict:
        return self.http.get(f"/agents/{self.agents()[name]['id']}").json()

    def until(self, what, seconds=60):
        end = time.monotonic() + seconds
        while not (got := what()):
            assert time.monotonic() < end, self.d.tail()
            time.sleep(0.2)
        return got

    def messages(self) -> list[tuple]:
        return [(m["text"], m["state"], m["to_name"]) for m in self.http.get(f"/chats/{self.id}").json()["messages"]]

    def file(self, d, path) -> str:
        return self.http.get(f"/jobs/{d['job_id']}/patches/{d['frozen_digest']}/file", params={"path": path}).text


@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_an_agent_goes_on_and_can_be_steered(swarmd, fake_stack, tmp_path, cli):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, (cli, "main"))

    # the orchestrator gives the first message to a new agent
    s.routes("Make a shop", "Flint makes it.", **work(("new", "Make shop.py")))
    s.does(FIRST + "Make shop.py", "echo 'x = 1' > shop.py; echo made it", says="Made shop.py.")
    r = s.say("Make a shop")
    d = s.end(r["job_id"])
    assert s.file(d, "shop.py") == "x = 1\n"
    assert [(a["name"], a["role"], a["summary"]) for a in team(d)] == [
        ("Orchestrator", "route", "Flint makes it."), ("Flint", "work", "Made shop.py.")]
    assert [(m["kind"], m["text"]) for m in d["messages"]][:2] == [("ask", "Make a shop"), ("task", "Make shop.py")]
    flint = s.look("Flint")
    [t] = flint["turns"]
    assert (t["from"], t["task"], flint["remembers"], flint["working"]) == ("orchestrator", "Make shop.py", True, False)
    assert any(x["output"] == "made it" for x in t["steps"]), t["steps"]

    # the second one goes to the same agent, which remembers; the person tells it something while it works
    s.routes("Add tax", "Flint goes on.", **work(("Flint", "Add the tax")))
    s.does(NEXT + "Add the tax", "echo 'tax = 2' >> shop.py", "sleep 60; echo late > late.py", says="Added it.")
    s.does(TOLD + "Use cents", "echo 'cents = 3' >> shop.py", says="Now in cents.")
    s.does(ROUTE + "And a README", says="Somebody could do that.")
    s.does("The person asks you:\n\nAnd a README", "echo more >> README.md", says="Wrote it.")
    r2 = s.say("Add tax")
    assert r2["id"] == r["id"]
    s.until(lambda: any("sleep 60" in x["text"] + x["detail"] for x in s.look("Flint")["turns"][-1]["steps"]))
    told = time.monotonic()
    assert s.say("Use cents", s.agents()["Flint"]["id"])["state"] == "telling"
    waits = s.say("And a README")
    assert waits["state"] == "waiting"
    s.until(lambda: ("Use cents", "told", "Flint") in s.messages(), 20)
    took = time.monotonic() - told
    d = s.end(r2["job_id"])
    assert s.file(d, "shop.py") == "x = 1\ntax = 2\ncents = 3\n" and "late.py" not in str(d["evidence"])
    assert took < 15, took
    assert [a["name"] for a in team(d)] == ["Orchestrator", "Flint"]
    assert team(d)[-1]["summary"] == "Now in cents."
    asked = [q["body"] for q in fake_stack.requests() if TOLD.strip() in q["body"]]
    assert asked and all("Make shop.py" in q and "Made shop.py." in q for q in asked)          # all of its conversation is there
    turn = s.look("Flint")["turns"][-1]
    assert turn["vitals"]["input"] < 1500 and turn["vitals"]["calls"] >= 3, turn["vitals"]            # of this turn, not of all turns
    assert ("ask", "Use cents") in [(m["kind"], m["text"]) for m in d["messages"]]

    # the one that waited started by itself, and nobody knows a plan for it: one new agent gets the message as it is
    job = s.until(lambda: next((m["job_id"] for m in s.http.get(f"/chats/{s.id}").json()["messages"] if m["text"] == "And a README"), None))
    d = s.end(job)
    assert "x = 1" in s.file(d, "shop.py") and s.agents()["Opal"]["turns"] == 1

    # a question to one agent: no orchestrator, no new agent, and it knows
    s.does(DIRECT + "What did you make?", says="A shop with tax, in cents.")
    d = s.end(s.say("What did you make?", s.agents()["Flint"]["id"])["job_id"], "no_candidate")
    assert d["reason"] == "answered" and [a["name"] for a in team(d)] == ["Flint"]
    assert [(m["kind"], m["text"]) for m in d["messages"]][-1] == ("answer", "A shop with tax, in cents.")
    assert "Now in cents." in fake_stack.requests()[-1]["body"]

    # stopped in the middle, it still knows what it was doing
    s.does(DIRECT + "Paint it blue", "sleep 60", says="never")
    job = s.say("Paint it blue", s.agents()["Flint"]["id"])["job_id"]
    s.until(lambda: any("sleep 60" in x["text"] + x["detail"] for x in s.look("Flint")["turns"][-1]["steps"]))
    assert s.http.post(f"/jobs/{job}/cancel").status_code == 200
    s.end(job, "cancelled")
    s.does(DIRECT + "Go on", says="Fine.")
    job = s.say("Go on", s.agents()["Flint"]["id"])["job_id"]
    s.end(job, "no_candidate")
    assert "Paint it blue" in fake_stack.requests()[-1]["body"]
    assert s.look("Flint")["turns"][-1]["summary"] == "Fine."
    assert len(s.http.get("/chats").json()["chats"]) == 1 and sorted(s.agents()) == ["Flint", "Opal", "Orchestrator"]


def test_several_agents_do_parts_that_are_put_together(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "site"
    folder.mkdir()
    (folder / "page.py").write_text("title = 'old'\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    s.routes("Make a site", "Two do it.", **work(("new", "The front"), ("new", "The back")))
    s.does(FIRST + "The front", "echo \"title = 'front'\" > page.py; echo 1 > front.py", says="Front done.")
    s.does(FIRST + "The back", "echo \"title = 'back'\" > page.py; echo 2 > back.py", says="Back done.")
    s.does(WHOLE, "grep -c '<<<<<<<' page.py > seen.txt; echo \"title = 'both'\" > page.py", says="A whole site.")
    s.does(CHECKS, "ls > there.txt; cat page.py", "echo broken > page.py; echo 1 > evil.py; command -v swarm-say swarm-note swarm-find || echo no commands", says=checked("It has no index page."))
    d = s.end(s.say("Make a site")["job_id"])
    assert (s.file(d, "page.py"), s.file(d, "front.py"), s.file(d, "back.py"), s.file(d, "seen.txt")) == ("title = 'both'\n", "1\n", "2\n", "1\n")
    assert [a["name"] for a in team(d)] == ["Orchestrator", "Flint", "Opal", "Flint", "Checker"]        # code put it together, and Flint settled it
    [joined, *_] = [q for q in fake_stack.requests() if "- page.py" in q["body"]]
    assert "Front done." in joined["body"] and "Back done." in joined["body"]
    [merge] = [a for a in d["attempts"] if a["kind"] == "merge"]
    [task] = [m for m in d["messages"] if m["kind"] == "task" and m["to"] == merge["id"]]
    assert task["text"].startswith("put the parts together") and len(task["of"]) == 2 and merge["state"] == "succeeded"
    # what the checker did is gone, and what it thinks is only said
    assert "evil.py" not in s.http.get(f"/jobs/{d['job_id']}/patches/{d['frozen_digest']}").text
    assert d["card"]["risks"] == ["It has no index page."] and d["card"]["tag"] == "unproven" and team(d)[-1]["summary"] == "I looked at it."
    assert any("no commands" in q["body"] for q in fake_stack.requests() if CHECKS in q["body"])

    # the same two do the next round: one takes over from another
    s.routes("Add a shop", "Two of them.", do="work", agents=[{"name": "Flint", "task": "The cart"}, {"name": "Opal", "from": ["Flint"], "task": "The menu"}])
    s.does(NEXT + "The cart", "echo 3 > cart.py", says="Cart done.")
    s.does(NEXT + "The menu", "echo 4 > menu.py", says="Menu done.")
    s.does(CHECKS, says=checked())
    d = s.end(s.say("Add a shop")["job_id"])
    assert [a["name"] for a in team(d)][:1] + sorted(a["name"] for a in team(d)) == ["Orchestrator", "Checker", "Flint", "Opal", "Orchestrator"]
    assert (s.file(d, "cart.py"), s.file(d, "menu.py")) == ("3\n", "4\n") and d["card"]["risks"] == []
    ids = {a["name"]: a["id"] for a in team(d)}
    assert [(m["from"], m["to"], m["text"]) for m in d["messages"] if m["kind"] == "handover"] == [(ids["Flint"], ids["Opal"], "The front")]
    asked = [q["body"] for q in fake_stack.requests()]
    [took, *_] = [b for b in asked if "Flint worked on this before and hands it over to you" in b]
    assert "Its last task: The front" in took and "It said at the end: A whole site." in took and "front.py" in took and "Back done." in took
    routed = [b for b in asked if "The person writes now" in b and "Add a shop" in b][-1]
    assert "Its last tasks: The front" in routed and "Files it changed: seen.txt, front.py, page.py" in routed and "% full" in routed

    # and what one of them makes is checked by another, not by its maker
    s.routes("Add a blog", "Flint does.", **work(("Flint", "The blog")), check=True)
    s.does(NEXT + "The blog", "echo 6 > blog.py", says="Blog done.")
    s.does(CHECKS, "echo 7 > checked.py", says=checked("The blog has no dates.", says="The blog is right."))
    d = s.end(s.say("Add a blog")["job_id"])
    assert [a["name"] for a in team(d)] == ["Orchestrator", "Flint", "Checker"] and d["card"]["risks"] == ["The blog has no dates."]
    assert s.file(d, "blog.py") == "6\n" and "checked.py" not in s.http.get(f"/jobs/{d['job_id']}/patches/{d['frozen_digest']}").text
    assert sorted(set(s.agents()) - {"Put together", "Checker"}) == ["Flint", "Opal", "Orchestrator"]

    # an answer of the orchestrator is the whole round; started anew, nobody knows anything
    s.routes("What is here?", "A site.", do="answer")
    d = s.end(s.say("What is here?")["job_id"], "no_candidate")
    assert (d["reason"], [a["name"] for a in team(d)]) == ("answered", ["Orchestrator"])
    assert "Make a site" in fake_stack.requests()[-1]["body"]                 # it was there
    assert s.http.post(f"/chats/{s.id}/fresh").status_code == 200
    d = s.end(s.say("What is here?")["job_id"], "no_candidate")
    assert "Make a site" not in fake_stack.requests()[-1]["body"]
    assert s.http.post(f"/chats/{s.id}/folder").json() == {"looked": True}


def test_what_a_build_writes_is_built_anew_from_all_parts(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "page"
    files = {"package.json": json.dumps({"name": "page", "private": True, "scripts": {"build": "node build.js"}}), "web/start.txt": "start\n",
             "build.js": "const fs = require('fs'); fs.rmSync('app', {recursive: true, force: true}); fs.mkdirSync('app');\n"
                         "const all = fs.readdirSync('web').sort(); fs.writeFileSync('app/index.html', all.join('+') + '\\n'); fs.writeFileSync(`app/v${all.length}.js`, 'js\\n');\n",
             "app/index.html": "start.txt\n", "app/v1.js": "js\n"}
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text)
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    s.routes("Make a page", "Two do it.", **work(("new", "The front"), ("new", "The back")))
    for name in ("front", "back"):
        s.does(FIRST + f"The {name}", f"echo {name} > web/{name}.txt && npm run build && cat app/index.html", says=f"The {name} is done.")
    s.does(CHECKS, "cat app/index.html", says=checked())
    d = s.end(s.say("Make a page")["job_id"])
    assert [a["name"] for a in team(d)] == ["Orchestrator", "Flint", "Opal", "Checker"]          # nobody had to settle anything
    assert s.file(d, "app/index.html") == "back.txt+front.txt+start.txt\n" and s.file(d, "app/v3.js") == "js\n"
    changed = s.http.get(f"/jobs/{d['job_id']}/patches/{d['frozen_digest']}").text
    assert "app/v1.js" in changed and "app/v2.js" not in changed                                  # the old build is gone, and no part's own is left


def test_questions_then_parts_that_build_on_each_other(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    s.routes("Make a shop", "I need to know one thing.", do="ask", questions=["Which money?", "For whom?"])
    d = s.end(s.say("Make a shop")["job_id"], "no_candidate")
    assert d["reason"] == "answered" and [(a["name"], a["summary"]) for a in team(d)] == [("Orchestrator", "I need to know one thing.\n\n1. Which money?\n2. For whom?")]

    # the answer: what was asked for before counts too. The first plan has a mistake, so it goes back into the same conversation
    good = {"do": "work", "requirements": [{"id": 1, "words": "make a shop", "proof": "test", "expect": "cart.py has a cart"}, {"id": 2, "words": "in euros", "proof": "look"}],
            "assumed": ["one cart for each visitor"], "interfaces": [{"name": "cart", "between": ["cart", "page"], "spec": "cart.py: total(items)"}],
            "agents": [{"part": "page", "name": "new", "area": ["page.py"], "requirements": [2], "after": ["cart"], "task": "Write the page"},
                       {"part": "cart", "name": "new", "area": ["cart.py"], "requirements": [1], "task": "Write the cart"}]}
    s.routes("In euros", "Two do it.", **{**good, "interfaces": []})
    s.cases.insert(0, {"when": "Your plan cannot be carried out like this", "turns": plan("One does the cart, then one the page.", **good)})
    s.does(FIRST + "Write the cart", "echo 'def total(items): return 0' > cart.py", says="The cart is there.")
    s.does(FIRST + "Write the page", "sed 's/total/show/' cart.py > page.py; echo '# euros' >> cart.py", says="The page is there.")
    s.does(CHECKS, "cat cart.py page.py", says=checked())
    d = s.end(s.say("In euros, for me")["job_id"])
    assert [a["name"] for a in team(d) if a["role"] != "proof"] == ["Orchestrator", "Orchestrator", "Opal", "Flint", "Checker"]         # who is needed first starts first
    assert (s.file(d, "cart.py"), s.file(d, "page.py")) == ("def total(items): return 0\n# euros\n", "def show(items): return 0\n")
    asked = [q["body"] for q in fake_stack.requests()]
    assert any(CHECKS in b and "def show(items): return 0" in b for b in asked)                    # it saw the whole
    [routed, *_] = [b for b in asked if ROUTE_JSON + "In euros" in b]
    assert "- Which money?" in routed and "I need to know one thing." in routed
    [back, *_] = [b for b in asked if "Your plan cannot be carried out like this" in b]
    assert "no interface says what they agree on" in back and "- Which money?" in back
    [page, *_] = [b for b in asked if "Your part builds on these" in b]
    assert "cart.py: total(items) (you and Opal)" in page and "The cart is there." in page and "one cart for each visitor" in page and "{conflicts}" not in page


def test_the_terminal_app_has_one_swarm_for_its_folder(swarmd, fake_stack, tmp_path, monkeypatch):  # noqa: F811
    """What a person does: open it in a folder, write, steer an agent on its page, leave, and open it again."""
    from swarm.tui.app import SwarmApp
    from swarm.tui.prompt import Prompt
    from swarm.tui.views import Agents, Panel

    folder = tmp_path / "shop"
    folder.mkdir()
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    monkeypatch.setenv("SWARM_API_URL", swarmd.api)
    monkeypatch.setenv("SWARM_HOME", str(swarmd.home))
    s.routes("Make a shop", "Flint makes it.", **work(("new", "Make shop.py")))
    s.does(FIRST + "Make shop.py", "echo 'x = 1' > shop.py; echo made it", says="Made shop.py.")
    s.routes("Add tax", "Flint goes on.", **work(("Flint", "Add the tax")))
    s.does(NEXT + "Add the tax", "echo 'tax = 2' >> shop.py", "sleep 60", says="Added it.")
    s.does(TOLD + "Use cents", "echo 'cents = 3' >> shop.py", says="Now in cents.")
    s.routes("What is this?", "A shop.", do="answer")
    fake_stack.script(cases=s.cases)

    def screen(app) -> str:
        return "\n".join("".join(x.text for x in line).rstrip() for line in app.screen._compositor.render_strips())

    async def opened(script) -> None:
        app = SwarmApp(Path(swarmd.home), folder, own_service=False)
        async with app.run_test(size=(150, 60)) as pilot:
            async def until(*words, seconds=60) -> None:
                end = time.monotonic() + seconds
                while not all(w in screen(app) for w in words):
                    assert time.monotonic() < end, f"{words} not in\n{screen(app)}\n{swarmd.tail()}"
                    await pilot.pause(0.1)

            async def write(text) -> None:
                app.screen.query_one(Prompt).fill(text)
                await pilot.press("enter")
            await script(app, pilot, until, write)

    async def first(app, pilot, until, write) -> None:
        await until("the orchestrator decides")
        await write("Make a shop")
        await until("Flint makes it.", "Made shop.py.", "In your folder, 1 thing unproven · ")
        assert (folder / "shop.py").read_text() == "x = 1\n"
        await write("Add tax")
        await until("Running sleep 60")
        await write("What is this?")
        await until("1 waiting")
        await pilot.press("tab")
        await until("1 swarm · 1 agent working", "$ sleep 60")
        assert isinstance(app.screen, Agents)
        await pilot.press("enter")
        await until("Tell Flint something")
        assert isinstance(app.screen, Panel)
        await write("Use cents")
        await until("You  Use cents", "Now in cents.", "interrupted")
        await pilot.press("escape", "escape")
        await until("Flint was told", "A shop.", "Answered")
        assert (folder / "shop.py").read_text() == "x = 1\ntax = 2\ncents = 3\n"
        await pilot.press("tab", "tab")
        await until("1 swarm · 0 agents working", "orchestrator", "Orchestrator → you  A shop.", "● Flint")

    async def again(app, pilot, until, write) -> None:
        await until("❯ Make a shop", "Now in cents.", "A shop.", "with Flint")
        await write("/new")
        await until("new agents")
        await write("What is this?")
        await until("A shop.")
        assert "Make a shop" not in fake_stack.requests()[-1]["body"]

    asyncio.run(opened(first))
    asyncio.run(opened(again))
    assert len(s.http.get("/chats").json()["chats"]) == len(s.http.get("/world").json()["swarms"]) == 1


@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_agents_see_the_images_and_files_of_a_message(swarmd, fake_stack, tmp_path, cli):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "app.py").write_text("x = 1\n")
    s = Swarm(swarmd, fake_stack, folder, (cli, "main"))

    def given(label, name, data) -> dict:
        return {"label": label, "name": name, "data": base64.b64encode(data).decode()}

    def looks(when, path, *commands, says):
        s.does(when, *commands, says=says)
        tool = {"name": "Read", "input": {"file_path": path}} if cli == "claude" else {"name": "view_image", "input": {"path": path}}
        s.cases[0]["turns"].insert(0, {"tool_calls": [tool], "input_tokens": 100, "output_tokens": 10})

    def pictures() -> int:
        """In the longest request so far."""
        return max(q["body"].count('"type":"image"') + q["body"].count('"type":"input_image"') for q in fake_stack.requests())
    s.routes("Make it like", "Flint does.", **work(("new", "Copy the design")))
    looks(FIRST + "Copy the design", "/work/attached/1/2-image.png", "cat /work/attached/1/1-spec.txt > spec.py; touch /work/attached/1/x || echo locked",
          "sleep 60", says="Copied.")
    looks(TOLD + "Now like", "/work/attached/2/1-image.png", "echo done > told.py", says="Changed.")
    r = s.say("Make it like [Image #1], see @~/spec.txt and @app.py", files=[
        given("@~/spec.txt", "spec.txt", b"y = 2\n"), given("[Image #1]", "image.png", png()), {"label": "@app.py", "path": "app.py"}])
    s.until(lambda: "Flint" in s.agents())
    s.until(lambda: any("sleep 60" in x["text"] + x["detail"] for x in s.look("Flint")["turns"][-1]["steps"]))
    assert pictures() == 1
    asked = [q["body"] for q in fake_stack.requests() if "The person writes now" in q["body"]]
    assert asked and all("/work/attached/1/2-image.png" in q and "app.py in the project" in q for q in asked)
    s.say("Now like [Image #2]", s.agents()["Flint"]["id"], [given("[Image #2]", "image.png", png((0, 0, 200)))])
    d = s.end(r["job_id"])
    assert s.file(d, "spec.py") == "y = 2\n" and s.file(d, "told.py") == "done\n"
    assert pictures() == 2 and "locked" in str(s.look("Flint")["turns"][0]["steps"])
    assert http_files(s, d) == ["spec.py", "told.py"]                  # nothing of what was given is a result
    assert [m["files"][-1]["label"] for m in s.http.get(f"/chats/{s.id}").json()["messages"]] == ["@app.py", "[Image #2]"]


def http_files(s, d) -> list[str]:
    patch = s.http.get(f"/jobs/{d['job_id']}/patches/{d['frozen_digest']}").text
    return sorted(line.split(" b/")[1] for line in patch.splitlines() if line.startswith("diff --git"))


@pytest.mark.parametrize("cli,first,then", [("claude", "claude-haiku-5-5", "claude-sonnet-5-5"), ("codex", "gpt-5.5", "gpt-6.2-sol")])
def test_a_conversation_goes_on_with_another_model_and_effort(swarmd, fake_stack, tmp_path, cli, first, then):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, (cli, "main"))
    s.routes("Make a shop", "Flint makes it.", do="work", agents=[{"name": "new", "on": "main", "model": first, "effort": "low", "task": "Make shop.py"}])
    s.does(FIRST + "Make shop.py", "echo 'x = 1' > shop.py", says="Made shop.py.")
    d = s.end(s.say("Make a shop")["job_id"])
    [flint] = [a for a in team(d) if a["name"] == "Flint"]
    assert (flint["told"]["model"], flint["told"]["effort"], flint["told"]["by"]) == (first, "low", "orchestrator")

    def bodies(words):
        return [b for q in fake_stack.requests() if words in q["body"] and "Make shop.py" in q["body"] and (b := json.loads(q["body"])).get("model", "").startswith(("claude", "gpt"))]
    assert first in {b["model"] for b in bodies(FIRST.strip())}
    r = s.http.post(f"/chats/{s.id}/model", json={"who": s.agents()["Flint"]["id"], "model": then, "effort": "high"})
    assert r.status_code == 200, r.text
    s.routes("Add tax", "Flint goes on.", **work(("Flint", "Add the tax")))
    s.does(NEXT + "Add the tax", "echo 'tax = 2' >> shop.py", says="Added it.")
    d = s.end(s.say("Add tax")["job_id"])
    assert s.file(d, "shop.py") == "x = 1\ntax = 2\n"
    went_on = [b for b in bodies(NEXT.strip()) if b["model"] == then]
    assert went_on and "Made shop.py." in json.dumps(went_on[0])                       # the same conversation, with the other model
    effort = went_on[0].get("reasoning", {}).get("effort") if cli == "codex" else went_on[0].get("output_config", {}).get("effort")
    assert effort == "high", {k: v for k, v in went_on[0].items() if k not in ("messages", "input", "tools", "system", "instructions")}
