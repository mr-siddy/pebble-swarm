"""The project's log in whole rounds: the real runner and database, only the agents' sessions and the judge are played."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from swarm import environment, findings
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_choosing import Passes, lab, says  # noqa: F401 - fixture
from tests.test_runner import Clock, new_runner
from tests.test_talk_rounds import Acts, begin, finish, gives, pause, play


class Runs(Passes):
    """`codes`: how each command ends; an exception is raised. `hold`: it runs until this is set."""

    def __init__(self, codes=None, hold=None):
        super().__init__()
        self.codes, self.hold, self.ran, self.envs = codes or {}, hold, [], []

    def run_again(self, task, patch, command, timeout_s, env=None):  # noqa: F811
        self.ran.append((command, patch))
        self.envs.append(env)
        if self.hold is not None:
            assert self.hold.wait(20)
        code = self.codes.get(command, 0)
        if isinstance(code, Exception):
            raise code
        return SimpleNamespace(exit_code=code, stdout=f"{command} said this", stderr="", timed_out=False, oom_killed=False, unkillable=False)


@pytest.fixture
def judge(lab):  # noqa: F811
    lab.runner.grader = Runs()
    return lab.runner.grader


def note(me, text, **more):
    assert me.spec.talk.sent(me.conn, json.dumps({"note": text, **more}).encode())


def step_until(lab, what):  # noqa: F811
    for _ in range(1_000):
        if what():
            return
        lab.runner.step()
        pause(0.01)
    raise AssertionError("it did not happen")


def labels(lab) -> dict[str, str]:  # noqa: F811
    return {r["text"]: r["label"] for r in lab.db.execute("SELECT text, label FROM findings").fetchall()}


def asked(lab, name) -> str:  # noqa: F811
    """The last prompt of an agent."""
    return lab.acts.prompts[name][-1]


@pytest.fixture(autouse=True)
def prompts(monkeypatch):
    """Acts keeps what each was asked."""
    plays = Acts.__call__

    def call(self, sandbox, db_url, spec, **kw):
        before = len(self.seen)
        out = plays(self, sandbox, db_url, spec, **kw)
        name = next(n for n in (x[0] for x in self.seen[before:]) if out.cli.session == f"s-{n}")
        self.__dict__.setdefault("prompts", {}).setdefault(name, []).append(spec.run.argv[-1])
        return out
    monkeypatch.setattr(Acts, "__call__", call)


def test_what_one_finds_to_fail_reaches_the_others_now_and_later(lab, judge, monkeypatch):  # noqa: F811
    monkeypatch.setattr(findings, "COLLECT_S", 0.05)
    got = {}

    def flint(me):
        if me.role == "work" and "engine" in me.spec.run.argv[-1] and "whole" not in me.spec.run.argv[-1]:
            assert me.spec.talk.note["limit"] == findings.LIMIT
            note(me, "Asking twice is slow", failed=True, files=["app.py"], ran="pytest slow.py")
            note(me, "Caching helps", files=["engine.py"], ran="pytest quick.py")
            note(me, "Only an idea", ran="pytest wrong.py")
        return "ok"

    def opal(me):
        if "app.py" in me.spec.run.argv[-1] and "told" not in got:
            got["told"] = me.hears()
            mark, data = me.spec.talk.log(me.conn, "")
            got["log"] = [e["text"] for e in json.loads(data)]
        return "ok"
    judge.codes = {"pytest slow.py": 1, "pytest wrong.py": 2}
    d = play(lab, gives("Make the engine", "Make app.py"), {"Flint": flint, "Opal": opal})
    assert "> Asking twice is slow" in got["told"] and "Caching" not in got["told"] and got["log"] == ["Only an idea", "Caching helps", "Asking twice is slow"]
    assert [(f["by"], f["text"]) for f in d["findings"]] == [("Flint", "Asking twice is slow"), ("Flint", "Caching helps"), ("Flint", "Only an idea")]

    step_until(lab, lambda: len(judge.ran) == 3 and lab.runner._note is None)          # also after the round has ended
    assert labels(lab) == {"Asking twice is slow": "proven", "Caching helps": "proven", "Only an idea": "unproven"}
    [mine] = [a["patch_digest"] for a in d["attempts"] if a.get("name") == "Flint"]
    assert {p for _, p in judge.ran} == {lab.runner.objects.get(mine)}                 # each on the result of that turn

    play(lab, gives("Paint app.py"))
    assert "proven not to work, Flint:\n> Asking twice is slow" in asked(lab, "Orchestrator") and "Only an idea" not in asked(lab, "Orchestrator")
    assert "> Asking twice is slow" in asked(lab, "Jasper") and "Caching helps" not in asked(lab, "Jasper")
    assert len(judge.ran) == 3


def test_proven_ends_when_the_project_becomes_another(lab, judge):  # noqa: F811
    play(lab, gives("a"), {"Flint": lambda me: note(me, "all is well", ran="pytest") or "ok"})
    step_until(lab, lambda: labels(lab) == {"all is well": "proven"})
    play(lab, says(do="answer"))
    assert labels(lab) == {"all is well": "proven"}           # its result is now in the project, and nothing else
    play(lab, gives("b"))
    assert labels(lab) == {"all is well": "proven"}
    (lab.folder / "app.py").write_text("x = 2\n")             # by the person, and what Opal made is in the project now
    play(lab, says(do="answer"))
    assert labels(lab) == {"all is well": "unproven"}


def test_a_command_has_the_packages_that_its_agent_had(lab, judge, monkeypatch):  # noqa: F811
    env, asked_for = environment.Env(environment.Recipe()), []
    monkeypatch.setattr(lab.runner, "_agents_env", lambda job_id, task, tree: asked_for.append(tree) or env)
    play(lab, gives("a"), {"Flint": lambda me: note(me, "The build works", ran="npm run build") or "ok"})
    step_until(lab, lambda: labels(lab) == {"The build works": "proven"})
    assert judge.envs == [env] and asked_for


def test_no_round_waits_for_a_command_and_a_restart_goes_on(lab, judge, home, now):  # noqa: F811
    judge.hold = threading.Event()
    try:
        job = begin(lab, gives("a"), {"Flint": lambda me: note(me, "one", ran="pytest") or note(me, "two", ran="pytest 2") or "ok"})
        assert finish(lab, job)["outcome"] == "accepted" and len(judge.ran) <= 1
        step_until(lab, lambda: len(judge.ran) == 1)
        lab.runner.close()
    finally:
        judge.hold.set()
    again = Runs({"pytest": RuntimeError("docker went away")})
    lab.runner = new_runner(home, Clock(now), again, lab.acts, max_parallel=50)
    lab.runner.recover()
    step_until(lab, lambda: "two" in labels(lab) and labels(lab)["two"] == "proven")
    for _ in range(20):
        lab.runner.step()
    assert labels(lab) == {"one": "unproven", "two": "proven"} and [c for c, _ in again.ran] == ["pytest", "pytest 2"] and lab.runner.errors == []


@pytest.mark.parametrize("strategy,route", [("independent_branches", ""), ("orchestrated", says(do="compete", task="x"))])
def test_who_must_not_see_each_other_has_no_log(lab, judge, strategy, route):  # noqa: F811
    from uuid import uuid4
    has = []

    def act(me):
        has.append((me.spec.talk.say, me.spec.talk.note, me.spec.talk.log, me.spec.talk.commands()))
        assert "swarm-note" not in " ".join(me.spec.run.argv) and "swarm-find" not in " ".join(me.spec.run.argv)
        return "ok"
    lab.runner.session_fn = lab.acts = Acts(route, {n: act for n in ("Flint", "Opal", "Jasper", "Slate")})
    r = lab.client.post("/chats", json={"id": str(uuid4()), "text": "x", "folder": str(lab.folder), "strategy": strategy})
    assert r.status_code == 200, r.text
    finish(lab, r.json()["job_id"])
    assert len(has) >= 2 and all(h == (None, None, None, {}) for h in has)


def test_one_that_only_answers_reads_and_writes_nothing(lab, judge):  # noqa: F811
    play(lab, gives("a"), {"Flint": lambda me: note(me, "from before") or "ok"})
    has = {}

    def flint(me):
        if me.role == "reply":
            has["log"], has["note"] = me.spec.talk.log(me.conn, "")[1], me.spec.talk.note
            note(me, "it writes a file by itself")
            return "Because."
        return "ok"

    def opal(me):
        me.say("Flint", "why?")
        assert "Because." in me.hears()
        return "ok"
    play(lab, gives("b"), {"Opal": opal, "Flint": flint})
    assert has["note"] is None and b"from before" in has["log"] and labels(lab) == {"from before": "unproven"}
