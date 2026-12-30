"""Whole rounds made up at random, with the real runner, database and git: any plan, any login, turns that end in any way, and
something that happens in the middle. Only the agents' sessions and the runs of tests are played, by dice that fall the same
way for the same turn, so that a round with a restart can be compared to one without.

`SWARM_ROUNDS=500 pytest tests/test_random_rounds.py` runs more of them. The rules alone: tests/test_orchestrator.py."""
from __future__ import annotations

import os
import random
import threading
from collections import Counter
from datetime import timedelta
from uuid import UUID

import pytest

from swarm import environment, ledger, metering, orchestrator, sources, store
from swarm.agents import CliResult
from swarm.db import connect
from swarm.grader import GradeResult, Stage
from swarm.session import SessionResult
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_checking import RUNS_AT, finds, started
from tests.test_choosing import Lab, lab  # noqa: F401 - fixture
from tests.test_requirements import Swarm, Tests, Work, gives
from tests.test_runner import Clock, new_runner

ROUNDS = int(os.environ.get("SWARM_ROUNDS", 12))
LOGINS = ("all", "claude", "codex", "own")
EVENTS = ("", "restart", "cancel", "money", "time", "limit")
WISHES = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it sells"}, {"id": 2, "words": "in blue", "proof": "test", "expect": "it is blue"},
          {"id": 3, "words": "and nice", "proof": "look", "expect": "it looks good"}]
MESSAGE = "Make a shop in blue and nice"
RUNNING = "\n\ndef test_a(app):\n    pass\n"                 # a test of the running project


class Dice(Work):
    """What a turn does depends on the seed, on what it is for, and on how many of the kind came to an end before it."""

    def __init__(self, folder, seed) -> None:
        super().__init__(folder)
        folder.mkdir()
        self.seed, self.lost, self.now, self.most, self.count = seed, True, Counter(), Counter(), threading.Lock()

    def __call__(self, sandbox, db_url, spec, clock=None, **kw):
        with connect(db_url) as conn:
            t = conn.execute("SELECT t.job_id, t.role, t.source, t.lane FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.id = %s", (spec.attempt_id,)).fetchone()
            nth = conn.execute("SELECT count(*) AS n FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE t.job_id = %s AND t.role = %s AND t.lane = %s AND a.state <> 'running'",
                               (t["job_id"], t["role"], t["lane"])).fetchone()["n"]
        with self.count:
            self.now[t["source"]] += 1
            self.most[t["source"]] = max(self.most[t["source"]], self.now[t["source"]])
        try:
            return self.turn(spec, t["role"], t["lane"], nth)
        finally:
            with self.count:
                self.now[t["source"]] -= 1

    def turn(self, spec, role, lane, nth):
        x = random.Random(f"{self.seed}/{role}/{lane}/{nth}")
        if self.lost and role != "route" and x.random() < 0.1:
            raise RuntimeError("the container is gone")
        patch, said, tests = b"", "Done.", {}
        if role == "route":
            said = self.route[0]
        elif role == "proof":
            tests = {f"test_r{n}.py": f"SECRET-OWN {n} {x.random()}{RUNNING * (x.random() < 0.3)}".encode() for n in (1, 2) if x.random() < 0.8}
        elif role == "check":
            wrong = [n for n in (1, 2) if x.random() < 0.6]
            files = {f".proof/test_r{n}.py": f"SECRET-CHECK {n} {x.random()}{RUNNING * (x.random() < 0.3)}" for n in (1, 2) if x.random() < 0.4}
            said, _ = finds(wrong=wrong, risks=["Slow."] * (x.random() < 0.3))
            tests = {f.removeprefix(".proof/"): t.encode() for f, t in files.items()}
        elif role == "work":
            files = {f"d{lane}/{nth}": f"{x.random()}\n"} if x.random() < 0.85 else {}
            if x.random() < 0.25:
                files["same"] = f"{x.random()}\n"
            if x.random() < 0.2:
                files[f"d{lane}/bad"] = f"{'WRONG' if x.random() < 0.6 else 'right'}\n"
            if x.random() < 0.5:
                files["same2" if x.random() < 0.1 else f"d{lane}/bad"] = "right\n"
            patch = self.patch(spec, files)
        if spec.talk:
            spec.talk.file.parent.mkdir(parents=True, exist_ok=True)
            spec.talk.file.write_bytes(b"kept")
        return SessionResult(patch, "", CliResult(True, {}, said, f"s-{role}-{lane}-{nth}"), 0, "completed", 1.0, True, tests)


class Judge:
    """What a test finds depends on the seed, its own text and the result. On the unchanged project it fails, as it should. Some
    are wrong, and fail always. One that does not pass at first is run three times, as the real grader does."""

    def __init__(self, seed) -> None:
        self.seed = seed

    def __call__(self, patch, tests, runs):
        def one(text):
            x = random.Random(f"{self.seed}/{text}/{patch}")
            if not patch or random.Random(f"{self.seed}/{text}").random() < 0.3:
                return ("failed",) * 3
            kinds = x.choice([("passed",) * 3] * 6 + [("failed",) * 3] * 3 + [("failed", "passed", "passed"), ("error",) * 3])
            return kinds[:runs] if kinds[0] == "passed" else kinds
        return {n: one(t) for n, t in tests.items()}


def made_up(x, two_ways=False) -> str:
    n = x.randint(1, 4)
    old = x.randrange(2 * n) if two_ways else None              # which part the agent gets that is there
    agents = [{"part": f"p{i}", "name": "Flint" if i == old else "new", "area": [f"d{i}/**"], "after": [f"p{m}" for m in range(i) if x.random() < 0.3],
               "requirements": x.choice([[1], [2], [1, 2], [1, 2, 3]]), "task": f"Do {i}."} for i in range(n)]
    agents[0]["requirements"] = [1, 2, 3]
    return gives(*agents, requirements=WISHES, check=x.random() < 0.3, **({"start": RUNS_AT} if two_ways else {}))


def logins(db, which) -> None:
    if which != "all":
        db.execute("DELETE FROM sources")
        sources.save(db, sources.build(kind="endpoint", agent="codex", name="own", model="qwen", base_url="http://localhost:11434/v1") if which == "own"
                     else sources.build(kind="subscription", agent=which, model="claude-sonnet-5-5" if which == "claude" else "gpt-6.2-sol"))


class Round:
    def __init__(self, swarm: Swarm, home, seed: int) -> None:  # noqa: F811
        self.swarm, self.home, self.seed, self.one, self.steps, self.quiet = swarm, home, seed, swarm.lab, 0, False

    def play(self, plan, event="", at=0, x=None) -> dict:
        one, db = self.one, self.swarm.db
        one.runner.session_fn.route = [plan]
        self.job = UUID(one.say(MESSAGE))
        self.swarm.job, done, still = str(self.job), False, 0
        for self.steps in range(8_000):
            row = store.job_row(db, self.job)
            if row["state"] == "closed":
                break
            if event and not done and self.steps >= at and row["state"] == "open" and (event != "restart" or self.seed % 3 == 0 or not self.at_work()):
                done = True
                self.happens(event, row, x)
            if one.runner.step():
                still = 0
                continue
            one.runner._wake.wait(0.01)
            one.runner._wake.clear()
            still = 0 if one.runner._checks or one.runner._sessions else still + 1
            if still > 1:                                       # only the clock can change something
                one.runner.clock.advance(min(60 * still, 600))
        assert store.job_row(db, self.job)["state"] == "closed", (self.seed, event, store.job_row(db, self.job))
        assert one.runner.errors == [] and ledger.check_invariants(db, self.job, settled=True) == [], self.seed
        return one.client.get(f"/jobs/{self.job}/detail").json()

    def at_work(self) -> bool:
        return self.swarm.db.execute("SELECT 1 FROM attempts WHERE job_id = %s AND state = 'running'", (self.job,)).fetchone() is not None

    def happens(self, event, row, x) -> None:
        one, db, now = self.one, self.swarm.db, self.one.runner.clock()
        if event == "restart":
            self.quiet = not self.at_work()
            one.runner.close()
            one.runner = new_runner(self.home, Clock(now), one.runner.grader, one.runner.session_fn, max_parallel=50)
            one.runner.recover()
        elif event == "cancel":
            one.client.post(f"/jobs/{self.job}/cancel")
        elif event == "money":
            db.execute("UPDATE jobs SET cap_micros = %s WHERE id = %s", (ledger.committed(db, self.job) + 1, self.job))      # what is set aside, and no more
        elif event == "time":
            one.runner.clock.advance(max(0, (row["deadline"] - now).total_seconds() - x.randrange(900)))
        elif event == "limit":
            for s in db.execute("SELECT supplier FROM sources").fetchall():
                if x.random() < 0.8:
                    metering.record_throttle(db, s["supplier"], now + timedelta(minutes=x.choice([1, 8, 30, 500])), None)

    def turns(self) -> list[tuple]:
        return sorted((a["role"], a["lane"], a["wave"]) for a in self.swarm.db.execute(
            "SELECT t.role, t.lane, t.wave FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s AND a.state = 'succeeded' AND t.role <> 'proof'", (self.job,)).fetchall())

    def check(self, d, event) -> None:
        turns = self.swarm.db.execute("SELECT t.role, t.lane, t.wave, a.state FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s", (self.job,)).fetchall()
        most = Counter((t["role"], t["lane"] if t["role"] == "work" else 0, t["wave"] == 1) for t in turns)
        ends = store.job_row(self.swarm.db, self.job)["plan"].get("ends") or {} if store.job_row(self.swarm.db, self.job)["plan"] else {}
        context = (self.seed, event, d["outcome"], d["reason"], most, d["card"])
        for (role, lane, first), n in most.items():
            limit = {"route": 4, "proof": 4, "check": orchestrator.CHECKS, "merge": 2 * orchestrator.TRIES}.get(role)
            if role in ("work", "merge", "check", "proof", "route"):
                assert n <= (limit or (orchestrator.TRIES + orchestrator.REPAIRS if first or lane == orchestrator.REPAIR else orchestrator.TRIES)), context
        if event == "cancel" and d["outcome"] == "cancelled":
            return
        if d["outcome"] == "accepted":
            states = [r["state"] for r in d["card"]["requirements"]]
            final = [e for e in d["evidence"] if e["stage"] == "final"][-1]
            files = self.swarm.files(d)
            assert "failed" not in states and d["card"]["tag"] != "failed" and not ends.get("failed") and not final["verdict"].startswith("rejected"), context
            assert not any("WRONG" in t or "<<<<<<<" in t for t in files.values()), context
            shown = self.swarm.db.execute("SELECT metrics FROM evidence WHERE job_id = %s AND artifact_digest = %s ORDER BY id DESC LIMIT 1", (self.job, d["frozen_digest"])).fetchone()
            assert "failed" not in {r["state"] for r in ((shown["metrics"].get("proof") or {}).get("requirements") or {}).values()}, context
        else:
            assert d["outcome"] in ("rejected", "no_candidate", "cancelled"), context
            assert d["outcome"] != "no_candidate" or event or not any(t["role"] == "work" and t["state"] == "succeeded" for t in turns) or not d["frozen_digest"], context


def begun(lab, home, tmp_path, seed) -> tuple[Round, random.Random, bool]:  # noqa: F811
    x = random.Random(seed)
    lab.runner.session_fn, lab.runner.grader = Dice(tmp_path, seed), Tests()
    lab.runner.grader.proofs = Judge(seed)
    one = Round(Swarm(lab), home, seed)
    if two_ways := x.random() < 0.4:                            # there is an agent, and it remembers all it can
        lab.runner.session_fn.lost = False
        one.play(gives({"part": "p0", "name": "new", "area": ["d0/**"], "requirements": [1, 2, 3], "task": "Begin."}, requirements=WISHES))
        # the project was started in another way than the plan says; which of them works depends on the result
        environment.keep_start(lab.db, UUID(lab.id), environment.Start("make old", "http://localhost:1"))
        started(one.swarm, lambda command, patch: random.Random(f"{seed}/{command}/{patch}").random() < 0.7)
        lab.db.execute("INSERT INTO vitals (attempt_id, facts, updated_at) SELECT id, '{\"context\": 90, \"window\": 100}', now() FROM attempts "
                       "ON CONFLICT (attempt_id) DO UPDATE SET facts = EXCLUDED.facts")
    return one, x, two_ways


@pytest.mark.parametrize("seed", range(ROUNDS))
def test_a_round_made_up_at_random(lab, home, now, tmp_path, seed):  # noqa: F811
    which, event = LOGINS[seed % len(LOGINS)], EVENTS[(seed + seed // 12) % len(EVENTS)]        # every login with every event in 24
    logins(lab.db, which)
    one, x, two_ways = begun(lab, home, tmp_path / "copies", seed)
    lab.runner.session_fn.lost = event != "restart"
    d = one.play(made_up(x, two_ways), event, x.randrange(4, 60), x)
    one.check(d, event)
    if which == "codex":
        assert max(lab.runner.session_fn.most.values()) == 1
    if event == "restart" and one.quiet:                        # nobody worked just then: the same as without it
        lab.runner.close()                                      # there is one at a time
        folder = tmp_path / "again"
        folder.mkdir()
        (folder / "app.py").write_text("x = 1\n")
        other = Lab(lab.client, lab.db, home, now, folder)
        try:
            again, x, _ = begun(other, home, tmp_path / "more", seed)
            other.runner.session_fn.lost = False
            e = again.play(made_up(x, two_ways))
        finally:
            other.runner.close()
        assert (d["outcome"], d["reason"], one.turns(), d["frozen_digest"], said(d)) == (e["outcome"], e["reason"], again.turns(), e["frozen_digest"], said(e)), seed


def said(d) -> tuple | None:
    return d["card"] and ([(r["state"], r["why"]) for r in d["card"]["requirements"]], d["card"]["risks"])
