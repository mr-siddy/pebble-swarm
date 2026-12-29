"""Choosing the team, through the API, the database and the runner; only the agents' sessions are played."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from swarm import sources, store, team
from swarm.agents import CliResult
from swarm.db import connect
from swarm.session import SessionResult
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_runner import FIX, Clock, FakeGrader, new_runner, run

OPUS, SONNET, SOL, ASTRA = "claude-opus-5-6", "claude-sonnet-5-5", "gpt-6.2-sol", "gpt-6.3-astra"
MADE = "diff --git a/n{0}.py b/n{0}.py\nnew file mode 100644\n--- /dev/null\n+++ b/n{0}.py\n@@ -0,0 +1 @@\n+y = 2\n"
REFUSED = "There's an issue with the selected model (x). It may not exist or you may not have access to it."


def says(**plan) -> str:
    return f"So be it.\n\n```swarm\n{json.dumps(plan)}\n```"


class Plays:
    """Each session, as (name, source, model, effort). `route` is what the orchestrator says; `refuses` are (source, model)."""

    def __init__(self) -> None:
        self.route, self.refuses, self.seen, self.hold, self.lock = says(do="answer"), set(), [], None, threading.Lock()

    def __call__(self, sandbox, db_url, spec, clock=None, **kw):
        with connect(db_url) as conn:
            r = conn.execute("SELECT t.source, t.role, t.told, t.agent_id FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.id = %s",
                             (spec.attempt_id,)).fetchone()
            name = team.get(conn, r["agent_id"]).name
        with self.lock:
            self.seen.append((name, r["source"], r["told"]["model"], r["told"]["effort"]))
        assert r["told"]["model"] in spec.run.argv
        if (r["source"], r["told"]["model"]) in self.refuses:
            return SessionResult(b"", "", CliResult(False, {}, REFUSED), 1, "completed", 1.0)
        if r["role"] != "route" and self.hold is not None:
            self.hold.wait(20)
        return SessionResult(b"" if r["role"] == "route" else MADE.format(uuid4().hex).encode(), "", CliResult(True, {}, self.route if r["role"] == "route" else "Done."), 0, "completed", 1.0)


@pytest.fixture
def lab(client, db, home, now, tmp_path):  # noqa: F811
    for body in ({"agent": "claude", "model": SONNET}, {"agent": "claude", "model": SONNET, "name": "claude-2"}, {"agent": "codex", "model": SOL}):
        sources.save(db, sources.build(kind="subscription", **body))
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "app.py").write_text("x = 1\n")
    lab = Lab(client, db, home, now, folder)
    yield lab
    lab.runner.close()


class Passes(FakeGrader):
    def grade(self, task, patch, mode, **kw):  # noqa: F811
        return super().grade(task, FIX, mode, **kw)


class Lab:
    def __init__(self, client, db, home, now, folder: Path) -> None:  # noqa: F811
        self.client, self.db, self.folder, self.plays, self.id = client, db, folder, Plays(), str(uuid4())
        self.runner = new_runner(home, Clock(now), Passes(), self.plays, max_parallel=50)

    def say(self, text="Do it", route=None, picks=()) -> str:
        self.plays.route = route or self.plays.route
        self.plays.seen = []
        r = self.client.post("/chats", json={"id": self.id, "message_id": str(uuid4()), "text": text, "folder": str(self.folder), "picks": list(picks)})
        assert r.status_code == 200, r.text
        self.id = r.json()["id"]
        return r.json()["job_id"]

    def round(self, *a, **kw) -> dict:
        job = self.say(*a, **kw)
        run(self.db, self.runner, job, max_steps=300)
        assert self.runner.errors == []
        return self.client.get(f"/jobs/{job}/detail").json()

    def pick(self, who, model, effort="", ok=200):
        r = self.client.post(f"/chats/{self.id}/model", json={"who": who, "model": model, "effort": effort})
        assert r.status_code == ok, r.text
        return r.json()

    def agents(self) -> dict[str, dict]:
        return {a["name"]: a for a in self.client.get(f"/chats/{self.id}").json()["agents"]}


def new(n, **more) -> str:
    return says(do="work", agents=[{"name": "new", "task": f"part {i}", **more} for i in range(n)])


def test_the_orchestrator_gets_the_agents_it_asks_for(lab):
    route = says(do="work", agents=[{"name": "new", "on": "codex", "model": ASTRA, "effort": "high", "task": "a"},
                                    {"name": "new", "on": "claude", "model": OPUS, "task": "b"}, {"name": "new", "task": "c"}])
    d = lab.round(route=route)
    work = [x for x in lab.plays.seen if x[0] != "Orchestrator"]
    assert ("codex", ASTRA, "high") in [x[1:] for x in work] and (OPUS, "") in [x[2:] for x in work] and len(work) == 4      # and who puts it together
    assert (ASTRA, "high", "orchestrator") in [(a["told"]["model"], a["told"]["effort"], a["told"]["by"]) for a in d["attempts"] if a.get("agent_id")]


def test_many_claude_agents_at_once_and_codex_one_after_the_other(lab):
    lab.plays.hold = threading.Event()
    route = says(do="work", agents=[{"name": "new", "on": "codex" if i < 3 else "claude", "task": f"part {i}"} for i in range(12)])
    job = lab.say(route=route)
    for _ in range(400):
        if not lab.runner.step():
            lab.runner._wake.wait(0.02)
            lab.runner._wake.clear()
        if sum(x[1] != "codex" for x in lab.plays.seen) >= 10:
            break
    on = [x[1] for x in lab.plays.seen if x[0] != "Orchestrator"]
    assert on.count("codex") == 1 and len(on) == 10                 # the two that wait for Codex held up nobody
    lab.plays.hold.set()
    run(lab.db, lab.runner, job, max_steps=300)
    on = [x[1] for x in lab.plays.seen if x[0] != "Orchestrator"]
    assert on[:12].count("codex") == 3 and len(on) == 13


def test_the_persons_choice_wins_and_stays(lab):
    lab.round(route=new(1, on="claude", model=OPUS), picks=[{"who": "orchestrator", "model": "opus", "effort": "low"}])
    assert lab.plays.seen[0] == ("Orchestrator", lab.plays.seen[0][1], OPUS, "low") and lab.plays.seen[1][2:] == (OPUS, "")
    flint = next(a for n, a in lab.agents().items() if n != "Orchestrator")
    goes_on = says(do="work", agents=[{"name": flint["name"], "task": "more", "model": OPUS}])

    assert lab.pick("claude", "haiku", "low")["pick"] == {"on": "claude", "model": "claude-haiku-5-5", "effort": "low"}
    lab.round(route=goes_on)
    assert lab.plays.seen[0][2] == OPUS and lab.plays.seen[1] == (flint["name"], flint["source"], "claude-haiku-5-5", "low")

    lab.pick(flint["id"], "sonnet")
    lab.round(route=goes_on)
    assert lab.plays.seen[1][2] == "claude-sonnet-5-6"

    lab.pick(flint["id"], "codex/" + ASTRA)                        # another kind: it moves
    lab.round(route=goes_on)
    assert lab.plays.seen[1] == (flint["name"], "codex", ASTRA, "") and lab.agents()[flint["name"]]["cli"] == "codex"

    lab.pick(flint["id"], None)
    lab.pick("claude", None)
    lab.pick(lab.agents()["Orchestrator"]["id"], None)             # by its id, too
    lab.round(route=goes_on)
    assert lab.plays.seen[0][2] == SONNET and lab.plays.seen[1] == (flint["name"], "codex", SOL, "")
    assert lab.client.get(f"/chats/{lab.id}").json()["picks"] == {}


def test_a_model_chosen_before_the_first_message_counts_for_a_swarm_that_is_there(lab):
    lab.round()
    first, lab.id = lab.id, str(uuid4())
    lab.round(picks=[{"who": "orchestrator", "model": "fable"}])
    assert lab.id == first and lab.plays.seen[0][2] == "claude-fable-5-2"


def test_the_person_is_told_when_the_login_may_not_use_their_model(lab):
    lab.plays.refuses = {("claude", OPUS), ("claude-2", OPUS), ("codex", OPUS)}
    lab.round(route=new(1))
    lab.pick("orchestrator", "opus")
    d = lab.round()
    assert (d["outcome"], d["reason"]) == ("no_candidate", "model_refused") and len(lab.plays.seen) == 1
    kinds = {k["id"]: k for k in lab.client.get("/models").json()["kinds"]}
    assert [m["id"] for m in kinds["claude"]["models"] if m["refused"]] == [OPUS]
    lab.plays.refuses = set()                                        # the plan has changed
    lab.round()
    kinds = {k["id"]: k for k in lab.client.get("/models").json()["kinds"]}
    assert not any(m["refused"] for m in kinds["claude"]["models"])


def test_a_refused_choice_of_the_orchestrator_is_done_with_the_usual_model(lab):
    lab.plays.refuses = {("codex", ASTRA)}
    d = lab.round(route=new(1, on="codex", model=ASTRA))
    assert [x[2] for x in lab.plays.seen[1:]] == [ASTRA, SOL] and d["reason"] != "model_refused"
    lab.round(route=new(1, on="codex", model=ASTRA))
    assert [x[2] for x in lab.plays.seen[1:]] == [SOL]               # it is not asked for again


def test_what_cannot_be_chosen_is_said(lab):
    lab.round()
    assert "there is no model" in str(lab.pick("orchestrator", "gemini", ok=400))
    lab.pick("nobody", "opus", ok=400)
    lab.pick("codex", "opus", ok=400)
    assert lab.client.post(f"/chats/{lab.id}/model", json={"who": str(uuid4()), "model": "opus"}).status_code in (400, 404, 409)
    assert lab.client.post(f"/chats/{uuid4()}/model", json={"who": "claude", "model": "opus"}).status_code == 404
    assert lab.client.post("/models", json={"who": "orchestrator", "model": "opus"}).json()["pick"]["model"] == OPUS
    assert team.picks(lab.db, lab.id) == {}


# ---- agents are used again ----

def test_agents_there_take_the_next_tasks_check_put_together_and_hand_over(lab):
    def remember(*full):
        """The played sessions keep no conversation and report nothing: give them both."""
        for name, percent in full:
            aid = lab.agents()[name]["id"]
            lab.db.execute("UPDATE agents SET session = 's' WHERE id = %s", (aid,))
            lab.db.execute("INSERT INTO vitals (attempt_id, facts, updated_at) SELECT a.id, %s, now() FROM attempts a JOIN tasks t ON t.id = a.task_id "
                           "WHERE t.agent_id = %s ORDER BY a.created_at DESC LIMIT 1 ON CONFLICT (attempt_id) DO UPDATE SET facts = EXCLUDED.facts",
                           (Jsonb({"context": percent * 10, "compact_at": 1000, "window": 5000}), aid))

    def who() -> list[str]:
        return [x[0] for x in lab.plays.seen if x[0] != "Orchestrator"]
    lab.round(route=says(do="work", agents=[{"name": "new", "on": "claude", "why": "nobody is there", "task": "the cart"}, {"name": "new", "on": "codex", "task": "the tax"}]))
    assert sorted(who()) == ["Flint", "Jasper", "Opal"]                 # nobody was there who made none of the parts
    remember(("Flint", 40), ("Opal", 30), ("Jasper", 50))
    lab.db.execute("UPDATE evidence SET metrics = %s", (Jsonb({"gate": {"changes": [{"path": "cart.py"}, {"path": "b.py"}]}}),))

    d = lab.round(route=says(do="work", agents=[{"name": "Flint", "from": ["Opal"], "task": "the bill"}], check=True))
    assert who() == ["Flint", "Opal"]                                   # the other kind checks
    remember(("Flint", 90), ("Opal", 90))                               # what this round did to them changes nothing in its view
    seen = store.swarm_view(lab.db, lab.db.execute("SELECT id FROM jobs ORDER BY created_at DESC LIMIT 1").fetchone()["id"])
    flint, opal, jasper = sorted(seen.agents, key=lambda a: ("Flint", "Opal", "Jasper").index(a.name))
    assert (flint.tasks, flint.task, flint.said, flint.full) == (("the cart",), "the cart", "Done.", 40)      # as before the round
    assert flint.files == ("cart.py", "b.py")
    assert (opal.tasks, opal.full, opal.on) == (("the tax",), 30, "codex") and jasper.tasks == ("put the parts together and check the whole",)

    team_ = {a["name"]: a for a in d["attempts"] if a["kind"] == "explore"}
    [over] = [m for m in d["messages"] if m["kind"] == "handover"]
    assert (over["to"], over["text"], over["of"], over["good"], over["at"]) == (team_["Flint"]["id"], "the tax", [], None, team_["Flint"]["started_at"])
    assert over["from"] == team_["Opal"]["id"]                          # it has a turn in this round, too: it checked
    assert team_["Flint"]["told"]["handed"] == [{"agent": lab.agents()["Opal"]["id"], "about": "the tax"}]

    remember(("Flint", 40), ("Opal", 30), ("Jasper", 50))
    lab.round(route=says(do="work", agents=[{"name": "Flint", "task": "one"}, {"name": "Opal", "from": ["Jasper"], "task": "two"}]))
    assert sorted(who()[:2]) == ["Flint", "Opal"] and who()[2] == "Jasper"
    d = lab.round(route=says(do="work", agents=[{"name": "new", "why": "all are full", "from": ["Jasper"], "task": "three"}]))
    assert who() == ["Slate"]
    [over] = [m for m in d["messages"] if m["kind"] == "handover"]
    assert over["from"] == lab.agents()["Jasper"]["id"]                   # no turn here: the agent itself
    assert [a["told"]["why"] for a in d["attempts"] if a.get("name") == "Slate"] == ["all are full"]
