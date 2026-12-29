"""Agents that write to each other in whole rounds: the real runner and database, only the agents' sessions are played."""
from __future__ import annotations

import json
import threading
from uuid import UUID, uuid4

from swarm import ledger, store, team
from swarm.agents import CliResult
from swarm.db import connect
from swarm.session import SessionResult
from swarm.strategies import decide
from swarm.tui import feed
from swarm.views import Wait
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_choosing import MADE, lab, says  # noqa: F401 - fixture
from tests.test_runner import Clock, new_runner, run


def gives(*tasks) -> str:
    return says(do="work", agents=[{"name": "new", "on": "claude", "task": t} for t in tasks])


def pause(seconds=0.02) -> None:
    threading.Event().wait(seconds)


class Actor:
    def __init__(self, conn, spec, name, role):
        self.conn, self.spec, self.name, self.role = conn, spec, name, role

    def say(self, to, text):
        return self.spec.talk.sent(self.conn, json.dumps({"to": to, "text": text}).encode())

    def hears(self):
        """The next message for it."""
        for _ in range(500):
            if got := self.spec.talk.heard(self.conn):
                assert self.spec.talk.load(got[0]) == {}         # as swarm.session does with every message
                self.spec.talk.told(self.conn, got[0]["id"])
                return got[0]["text"]
            pause()
        raise AssertionError(f"{self.name} heard nothing")


class Acts:
    """Every session: `script[name, role]` or `script[name]` is called with an Actor and returns the final message. All remember."""

    def __init__(self, route, script):
        self.route, self.script, self.seen, self.failed = route, script, [], []

    def __call__(self, sandbox, db_url, spec, clock=None, **kw):
        with connect(db_url) as conn:
            r = conn.execute("SELECT t.role, t.agent_id FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.id = %s", (spec.attempt_id,)).fetchone()
            me = Actor(conn, spec, team.get(conn, r["agent_id"]).name, r["role"])
            self.seen.append((me.name, me.role))
            act = self.script.get((me.name, me.role)) or self.script.get(me.name)
            try:
                said = self.route if me.role == "route" else act(me) if act else "Done."
            except AssertionError as e:
                self.failed.append(e)
                raise
        spec.talk.file.parent.mkdir(parents=True, exist_ok=True)
        spec.talk.file.write_bytes(b"kept")
        patch = b"" if me.role == "route" else MADE.format(uuid4().hex).encode()
        return SessionResult(patch, "", CliResult(True, {}, said, f"s-{me.name}"), 0, "completed", 1.0, True)


def begin(lab, route, script) -> str:  # noqa: F811
    lab.runner.session_fn = lab.acts = Acts(route, script)
    return lab.say(route=route)


def finish(lab, job) -> dict:  # noqa: F811
    run(lab.db, lab.runner, job, max_steps=2_000)
    assert lab.runner.errors == [] and lab.acts.failed == []
    assert ledger.check_invariants(lab.db, UUID(job), settled=True) == []
    return lab.client.get(f"/jobs/{job}/detail").json()


def play(lab, route, script=None) -> dict:  # noqa: F811
    return finish(lab, begin(lab, route, script or {}))


def said(lab) -> list[str]:  # noqa: F811
    return [r["text"] for r in lab.db.execute("SELECT text FROM agent_messages ORDER BY created_at, id").fetchall()]


def test_two_at_work_write_to_each_other_and_an_earlier_one_is_woken(lab):  # noqa: F811
    play(lab, gives("the field"))
    got = {}

    def shown():
        """The agents as the terminal app shows them: of now, only talking, and in the bar."""
        [swarm] = lab.client.get("/world").json()["swarms"]
        details = {r["job_id"]: lab.client.get(f"/jobs/{r['job_id']}/detail").json() for r in swarm["rounds"]}
        return [[a["name"] for a in some] for some in feed.focus(swarm, details)]
    assert shown() == [["Orchestrator", "Flint"], [], []]

    def opal(me):
        assert me.spec.talk.say["names"] == ["Jasper", "Orchestrator", "Flint"]
        while not me.say("Jasper", "which name?"):       # it may not have started yet
            pause()
        got["jasper"] = me.hears()
        me.say("Flint", "why cents?")
        got["flint"] = me.hears()
        return "Opal is done."

    def jasper(me):
        got["asked"] = me.hears()
        me.say("Opal", "total")
        return "Jasper is done."

    def flint(me):
        if me.role == "work":
            return "One whole."
        argv = me.spec.run.argv
        assert me.role == "reply" and "> why cents?" in argv[-1] and argv[argv.index("--resume") + 1] == "s-Flint"
        assert me.spec.talk.say["answering"] == "Opal" and me.spec.parent_patch == b""
        got["meanwhile"] = shown()
        return 'No floats.\n\n```swarm\n{"do": "answer"}\n```'
    d = play(lab, gives("a", "b"), {"Opal": opal, "Jasper": jasper, "Flint": flint})
    assert got["meanwhile"] == [["Orchestrator", "Opal", "Jasper"], ["Flint"], []]
    assert shown() == [["Orchestrator", "Opal", "Jasper", "Flint"], [], []]
    assert d["outcome"] == "accepted" and "> which name?" in got["asked"] and "> total" in got["jasper"]
    assert "> No floats." in got["flint"] and "```" not in got["flint"]
    [answers] = [a for a in d["attempts"] if a.get("role") == "reply"]
    assert (answers["name"], answers["patch_digest"], answers["held_micros"]) == ("Flint", None, 0)
    names = {a["id"]: a["name"] for a in d["attempts"] if a["kind"] == "explore"}
    assert {(names[m["from"]], names[m["to"]], m["text"]) for m in d["messages"] if m["kind"] == "say"} == {      # the clock stands still
        ("Opal", "Jasper", "which name?"), ("Jasper", "Opal", "total"), ("Opal", "Flint", "why cents?"), ("Flint", "Opal", "No floats.")}
    assert [n for n, r in lab.acts.seen if r == "work"] == ["Opal", "Jasper", "Flint"]       # who answered puts it together, too


def test_a_round_ends_without_the_answer(lab):  # noqa: F811
    never = threading.Event()

    def flint(me):
        me.say("Orchestrator", "json or toml?")
        while ("Orchestrator", "reply") not in lab.acts.seen:
            pause()
        return "Done without."
    job = begin(lab, gives("a"), {"Flint": flint, ("Orchestrator", "reply"): lambda me: str(never.wait(30))})
    try:
        run(lab.db, lab.runner, job, max_steps=2_000, until="settling")
    finally:
        never.set()
    d = finish(lab, job)
    assert d["outcome"] == "accepted" and lab.acts.seen.count(("Orchestrator", "reply")) == 1 and said(lab) == ["json or toml?"]


def test_an_answer_that_fails_costs_no_memory(lab):  # noqa: F811
    play(lab, gives("a"))
    before = lab.db.execute("SELECT session FROM agents WHERE nth = 0 AND kind = 'worker'").fetchone()

    def opal(me):
        me.say("Flint", "why?")
        while not lab.db_reply_ended():
            pause()
        return "ok"

    def ended():
        with connect(lab.runner.config.database_url) as conn:
            return conn.execute("SELECT 1 FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE t.role = 'reply' AND a.state <> 'running'").fetchone()
    lab.db_reply_ended = ended
    job = begin(lab, gives("b"), {"Opal": opal})
    plays = lab.acts

    def fails(sandbox, db_url, spec, **kw):
        if "Only answer Opal" in spec.run.argv[-1]:
            return SessionResult(b"", "", CliResult(False, {}, "402 Payment Required: budget exhausted", ""), 1, "completed", 1.0)
        return plays(sandbox, db_url, spec, **kw)
    lab.runner.session_fn = fails
    d = finish(lab, job)
    assert d["outcome"] == "accepted" and before["session"] == "s-Flint" and said(lab) == ["why?"]
    assert lab.db.execute("SELECT session FROM agents WHERE nth = 0 AND kind = 'worker'").fetchone() == before


def test_a_new_agent_that_was_lost_goes_on_under_its_name(lab):  # noqa: F811
    def flint(me):
        if lab.acts.seen.count(("Flint", "work")) == 1:
            raise RuntimeError("docker went away")
        return "ok"
    d = play(lab, gives("a"), {"Flint": flint})
    assert d["outcome"] == "accepted" and [a["name"] for a in d["attempts"] if a["kind"] == "explore" and a["role"] == "work"] == ["Flint", "Flint"]


def test_a_restart_loses_no_message_and_tells_none_twice(lab, home, now):  # noqa: F811
    """swarmd ends while an agent is woken. Both sessions are lost, and the one that starts again asks again if it wants to."""
    play(lab, gives("x"))
    never = threading.Event()

    def asks(me):
        me.say("Flint", "why?")
        return str(never.wait(30))
    job = begin(lab, gives("a"), {"Opal": asks, "Flint": lambda me: str(never.wait(30))})
    for _ in range(2_000):
        lab.runner.step()
        if ("Flint", "reply") in lab.acts.seen:
            break
        lab.runner._wake.wait(0.01)
        lab.runner._wake.clear()

    def view():
        t = lab.runner._load_task(store.job_row(lab.db, UUID(job)))[0]
        return store.build_view(lab.db, UUID(job), t, now)
    assert [r.role for r in view().running] == ["work", "reply"] and view().asked == () and decide(view()) == Wait()
    lab.runner.close()
    never.set()

    def again(me):
        me.say("Flint", "why, please?")
        assert "> because" in me.hears()
        return "ok"
    lab.acts = Acts(lab.acts.route, {"Opal": again, "Flint": lambda me: "because"})
    lab.runner = new_runner(home, Clock(now), lab.runner.grader, lab.acts, max_parallel=50)
    lab.runner.recover()
    assert view().asked == () and view().running == ()                        # who asked is gone
    d = finish(lab, job)
    assert d["outcome"] == "accepted" and lab.acts.seen.count(("Flint", "reply")) == 1 and sorted(said(lab)) == ["because", "why, please?", "why?"]


def test_the_fixed_ways_of_working_have_no_command(lab):  # noqa: F811
    has = []
    lab.runner.session_fn = lab.acts = Acts("", {n: lambda me: has.append(me.spec.talk.say) or "ok" for n in ("Flint", "Opal", "Jasper", "Slate")})
    r = lab.client.post("/chats", json={"id": str(uuid4()), "text": "x", "folder": str(lab.folder), "strategy": "independent_branches"})
    assert r.status_code == 200, r.text
    finish(lab, r.json()["job_id"])
    assert has and set(has) == {None}
