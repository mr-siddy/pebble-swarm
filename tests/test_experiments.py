"""Experiments: the schedule, the driver against the real runner with scripted sessions, the
analysis, the API and the CLI. No model, login or container is used."""
from __future__ import annotations

import json
import threading
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from swarm import cli, experiment_report, experiments, jobs, metering, sources
from swarm.agents import CliResult
from swarm.metering import Usage
from swarm.session import SessionResult
from swarm.sources import build
from swarm.strategies import ADAPTIVE, INDEPENDENT, PLANNING, RESTARTED_SOLO, STRATEGIES
from tests.task_factory import bugfix_task
from tests.test_api import home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_cli import run as swarm_cli
from tests.test_runner import BAD, FIX, Clock, FakeGrader, new_runner

MODEL = "claude-sonnet-5-5"
TWO = [RESTARTED_SOLO, INDEPENDENT]
LIMITED = CliResult(False, {}, "You've hit your session limit · resets 3pm")


def done(tokens=1000):
    return CliResult(True, {MODEL: Usage(tokens, tokens, 0, 0)} if tokens else {}, "done")


# ---- schedule ----

def test_schedule_is_complete_random_and_repeatable():
    tasks = [f"t{i}" for i in range(8)]
    a = experiments.schedule(tasks, STRATEGIES, 3, seed=1)
    assert len(a) == len(set(a)) == 8 * 4 * 3
    assert a == experiments.schedule(tasks, STRATEGIES, 3, seed=1) != experiments.schedule(tasks, STRATEGIES, 3, seed=2)
    assert [r for _, r, _ in a] == [1] * 32 + [2] * 32 + [3] * 32       # whole repeats, one after another
    for i in range(0, len(a), 4):                                        # a task's strategies stay together
        assert len({(t, r) for t, r, _ in a[i:i + 4]}) == 1
    assert len({a[i][2] for i in range(0, len(a), 4)}) == 4              # and none always goes first


# ---- analysis ----

def r_(task, strategy, ok, cost=100, repeat=1, elapsed=10.0, outcome=None, unpriced=0):
    return {"task_path": task, "repeat": repeat, "strategy": strategy, "cost_micros": cost, "elapsed_s": elapsed,
            "outcome": outcome or ("accepted" if ok else "rejected"), "ttl_s": 100.0, "cap_micros": 1000,
            "sessions": 1, "unpriced": unpriced, "rate_limited": False, "shared": False}


def analysis(runs, finished=True, trial=False):
    out = experiment_report.analyse(runs, TWO, finished=finished, trial=trial, seed=1)
    return out, {s["strategy"]: s for s in out["strategies"]}, out["comparisons"][0]


def test_cost_per_accepted_includes_failed_runs_and_needs_the_deadline():
    runs = [r_("a", INDEPENDENT, True, 300), r_("b", INDEPENDENT, False, 500),
            r_("c", INDEPENDENT, True, 200, elapsed=101.0)]
    s = analysis(runs)[1][INDEPENDENT]
    assert (s["runs"], s["accepted"], s["late"], s["cost_micros"]) == (3, 1, 1, 1000)
    assert s["cost_per_accepted_micros"] == 1000 and s["outcomes"] == {"accepted": 2, "rejected": 1}
    assert [(w["time"], w["spend"]) for w in s["accepted_within"]] == [(1, 0), (1, 1), (1, 1), (1, 1)]
    assert analysis([])[1][INDEPENDENT]["cost_per_accepted_micros"] is None


def many(tasks, solo, swarm, solo_cost=100, swarm_cost=100, **kw):
    return [r for i in range(tasks) for r in (r_(f"t{i}", RESTARTED_SOLO, solo(i), solo_cost),
                                              r_(f"t{i}", INDEPENDENT, swarm(i), swarm_cost, **kw))]


def test_verdict_needs_enough_tasks_and_a_finished_experiment():
    clear = dict(solo=lambda i: i % 4 == 0, swarm=lambda i: True)
    c = analysis(many(12, **clear))[2]
    assert c["accepted_difference"]["value"] == 0.75 and c["accepted_difference"]["low"] > 0
    assert (c["acceptance"], c["cost"]) == ("more accepted", "cheaper")
    few = analysis(many(9, **clear))[2]
    assert few["acceptance"] == "inconclusive"
    assert few["accepted_difference"]["low"] is few["accepted_difference"]["high"] is few["cost_ratio"]["low"] is None
    assert analysis(many(12, **clear), finished=False)[2]["acceptance"] == "not finished"
    same = analysis(many(12, solo=lambda i: i % 2 == 0, swarm=lambda i: i % 3 == 0))[2]
    assert (same["acceptance"], same["cost"]) == ("inconclusive", "inconclusive")
    dear = analysis(many(12, solo=lambda i: True, swarm=lambda i: True, swarm_cost=300))[2]
    assert dear["cost_ratio"]["value"] == 3 and (dear["acceptance"], dear["cost"]) == ("inconclusive", "dearer")


def test_repeats_of_one_task_are_not_independent_evidence():
    runs = [r_("only", s, s == INDEPENDENT, repeat=i) for i in range(30) for s in TWO]
    c = analysis(runs)[2]
    assert (c["tasks"], c["pairs"], c["acceptance"]) == (1, 30, "inconclusive")
    assert c["accepted_difference"] == {"value": 1.0, "low": None, "high": None}


def test_undefined_cost_ratios_never_give_a_verdict():
    none = analysis(many(12, solo=lambda i: False, swarm=lambda i: False))[2]
    assert none["cost_ratio"] == {"value": None, "low": None, "high": None} and none["cost"] == "inconclusive"
    free = analysis(many(12, solo=lambda i: True, swarm=lambda i: True, solo_cost=0, swarm_cost=0))[2]
    assert free["cost"] == "inconclusive"
    never = analysis(many(12, solo=lambda i: True, swarm=lambda i: False))[2]     # infinitely dear: no upper bound
    assert never["cost_ratio"]["high"] is None and never["acceptance"] == "fewer accepted"


def test_only_pairs_both_have_run_are_compared():
    runs = many(12, solo=lambda i: True, swarm=lambda i: True) + [r_("extra", INDEPENDENT, False)]
    c = analysis(runs)[2]
    assert (c["tasks"], c["accepted_difference"]["value"]) == (12, 0.0)


def test_missing_usage_in_a_trial_means_no_cost_verdict():
    kw = dict(solo=lambda i: True, swarm=lambda i: True, solo_cost=300)
    assert analysis(many(12, **kw), trial=True)[2]["cost"] == "cheaper"
    assert analysis(many(12, **kw, unpriced=1), trial=True)[2]["cost"] == "inconclusive"


# ---- the driver, with the real API code and runner ----

class World:
    def __init__(self, db, client, clock, home, tasks):
        self.db, self.client, self.clock, self.home, self.tasks = db, client, clock, home, tasks
        client.app.state.clock = clock
        self.driver = client.app.state.experiment_driver
        self.session = lambda n: (FIX, done(), 0)       # what the n-th session returns
        self.n = 0
        self.runner = new_runner(home, clock, FakeGrader(), self._session)

    def _session(self, sandbox, db_url, spec, clock=None, *, image=None, **kw):
        self.n += 1
        patch, res, code = self.session(self.n)
        return SessionResult(patch, spec.handoff, res, code, "completed", 1.0)

    def body(self, **kw):
        return {"name": "e1", "mode": "trial", "source": "claude", "task_paths": [str(t.root) for t in self.tasks],
                "strategies": TWO, "order_seed": 5, **kw}

    def start(self, **kw):
        r = self.client.post("/experiments", json=self.body(**kw))
        assert r.status_code == 200, r.text
        return r.json()

    def get(self, name="e1"):
        r = self.client.get(f"/experiments/{name}")
        assert r.status_code == 200, r.text
        return r.json()

    def act(self, action, name="e1"):
        return self.client.post(f"/experiments/{name}/{action}")

    def go(self, until=lambda e: e["state"] != "running", steps=400):
        for _ in range(steps):
            self.driver.step()
            if not self.runner.step():
                self.runner._wake.wait(0.02)
                self.runner._wake.clear()
            e = self.get()
            if until(e):
                return e
        raise AssertionError(f"never got there: {e}")

    def restart(self):
        self.driver = experiments.Driver(self.driver.conn_factory, self.driver.submit, self.driver.clock)

    def tries(self):
        return self.db.execute("SELECT t.*, j.state AS job_state, j.outcome FROM experiment_tries t "
                               "LEFT JOIN jobs j ON j.id = t.job_id ORDER BY t.started_at, t.try").fetchall()


@pytest.fixture
def world(db, make_client, home, now, tmp_path):  # noqa: F811
    tasks = [bugfix_task(tmp_path / f"task-{n}", "swarm-task-python:2")[0] for n in "ab"]
    sources.save(db, build(kind="subscription", agent="claude", model=MODEL))
    sources.save(db, build(kind="api", agent="claude", model=MODEL))
    w = World(db, make_client(), Clock(now), home, tasks)
    yield w
    w.runner.close()


def test_a_trial_runs_every_combination_and_reports(world, db):
    plan = world.start(repeats=2)
    assert plan["runs"] == 8
    e = world.go()
    assert (e["state"], e["mode"], e["counted_runs"], e["cost_is_estimate"]) == ("done", "trial", 8, True)
    assert {s["strategy"]: (s["runs"], s["accepted"]) for s in e["report"]["strategies"]} == {s: (4, 4) for s in TWO}
    assert all(s["shared_runs"] == s["unpriced_sessions"] == 0 for s in e["report"]["strategies"])
    assert e["cost_micros"] > 0 and e["report"]["repeated"] == []
    assert e["report"]["notes"] == ["2 tasks so far; no interval or verdict is given below 10, whatever the numbers",
                                    "costs use the prices in the rate file, which may have changed since"]
    assert e["report"]["comparisons"][0]["acceptance"] == "inconclusive"      # two tasks prove nothing
    rows = db.execute("SELECT * FROM jobs ORDER BY created_at").fetchall()
    assert {r["auth_mode"] for r in rows} == {"owner_subscription"}
    # the same model, cap, deadline and session limit for every strategy
    assert len({(r["model"], r["cap_micros"], r["settings"]["ttl_s"], r["settings"]["max_sessions"]) for r in rows}) == 1
    assert [r["strategy"] for r in rows] == [r["strategy"] for r in e["runs"]]
    assert db.execute("SELECT count(*) AS n FROM ledger WHERE entry_type = 'charge'").fetchone()["n"] == 0


def test_failed_runs_count(world):
    world.session = lambda n: (BAD, done(), 0)
    world.start()
    e = world.go()
    assert e["state"] == "done" and e["report"]["repeated"] == []
    assert [s["outcomes"] for s in e["report"]["strategies"]] == [{"no_candidate": 2}] * 2


def test_runs_start_one_at_a_time_and_wait_for_other_jobs(world, db, task):  # noqa: F811
    other = world.client.post("/jobs", json={"task_path": str(task.root), "agent": "claude"}).json()["job_id"]
    world.start()
    for _ in range(3):
        world.driver.step()
    assert world.tries() == []
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'cancelled' WHERE id = %s", (other,))
    for _ in range(5):
        world.driver.step()
    assert len(world.tries()) == 1


@pytest.mark.parametrize("patch", [b"", FIX])      # whether the interrupted run would have been accepted
def test_usage_limit_pauses_and_the_run_is_repeated(world, db, patch):
    # in the second run; a count of sessions would not do, as the first run may start two at once
    world.session = lambda n: (patch, LIMITED, 1) if len(world.tries()) == 2 else (FIX, done(), 0)
    world.start()
    e = world.go()
    assert e["state"] == "paused" and "usage limit" in e["pause_reason"] and e["counted_runs"] == 1
    assert [t["state"] for t in world.tries()] == ["counted", "interrupted"]
    assert world.act("resume").status_code == 200       # still blocked: pauses again, uses nothing
    used = world.n
    while db.execute("SELECT 1 FROM jobs WHERE state <> 'closed'").fetchone():
        world.runner.step()
    e = world.go()
    assert e["state"] == "paused" and "blocked" in e["pause_reason"] and world.n == used and len(world.tries()) == 2
    world.clock.advance(sources.BLOCK_S + 1)
    world.act("resume")
    e = world.go()
    assert e["state"] == "done" and e["counted_runs"] == 4
    assert all(s["runs"] == 2 for s in e["report"]["strategies"])
    assert [r["reason"] for r in e["report"]["repeated"]] == ["the subscription's usage limit was reached"]


def test_restart_repeats_the_run_in_progress(world):
    world.start()
    world.driver.step()
    first = world.tries()[0]["job_id"]
    world.restart()
    e = world.go()
    assert e["state"] == "done" and e["counted_runs"] == 4
    assert [t["reason"] for t in world.tries() if t["state"] == "interrupted"] == [experiments.RESTARTED]
    assert jobs.get_job(world.db, first)["outcome"] == "cancelled"


def test_restart_between_creating_the_job_and_noting_it(world, db):
    world.start()
    world.driver.step()
    db.execute("UPDATE experiment_tries SET job_id = NULL")
    world.restart()
    world.driver.step()
    t = world.tries()[0]
    assert t["state"] == "interrupted" and jobs.get_job(db, t["job_id"])["cancel_requested_at"] is not None


def test_submission_that_failed_half_way_is_completed_not_doubled(world, db):
    world.start()
    world.driver.step()
    job = world.tries()[0]["job_id"]
    db.execute("UPDATE experiment_tries SET job_id = NULL")
    world.driver.step()
    assert [t["job_id"] for t in world.tries()] == [job]


def test_a_sleeping_computer_spoils_the_run(world):
    world.start()
    world.driver.step()
    world.clock.advance(3600)
    world.driver.step()
    assert [(t["state"], t["reason"]) for t in world.tries()] == [("interrupted", experiments.SLEPT)]
    assert world.get()["state"] == "running"


@pytest.mark.parametrize("change", ["task", "source"])
def test_a_changed_setup_pauses_instead_of_mixing(world, db, change):
    world.start()
    world.go(until=lambda e: e["counted_runs"] == 1)
    if change == "task":
        for t in world.tasks:
            (t.root / "prompt.md").write_text("Something else entirely.")
    else:
        db.execute("UPDATE sources SET model = 'claude-haiku-5-5' WHERE name = 'claude'")
    e = world.go()
    assert e["state"] == "paused" and "changed since the experiment was created" in e["pause_reason"]
    assert ("task_digest" if change == "task" else "model") in e["pause_reason"] and e["counted_runs"] == 1


def test_agents_that_never_work_are_a_broken_setup_not_a_result(world):
    world.session = lambda n: (b"", CliResult(False, {}, "unknown model"), 1)
    world.start()
    e = world.go()
    assert e["state"] == "paused" and "no agent session worked" in e["pause_reason"] and e["counted_runs"] == 0


def test_cancelling_a_runs_job_by_hand_pauses(world):
    world.start()
    world.driver.step()
    world.client.post(f"/jobs/{world.tries()[0]['job_id']}/cancel")
    e = world.go()
    assert e["state"] == "paused" and e["pause_reason"] == "its job was cancelled"


def test_pause_lets_the_run_finish_and_cancel_does_not(world, db):
    world.start()
    world.driver.step()
    assert world.act("pause").json()["state"] == "paused"
    e = world.go(until=lambda e: e["counted_runs"] == 1)
    for _ in range(3):
        world.driver.step()
    assert len(world.tries()) == 1 and e["pause_reason"] == experiments.BY_USER
    assert world.act("pause").status_code == 409
    world.act("resume")
    world.go(until=lambda e: len([r for r in e["runs"] if r["state"] == "running"]) == 1)
    assert world.act("cancel").json()["state"] == "cancelled"
    t = world.tries()[-1]
    assert (t["state"], t["reason"]) == ("interrupted", experiments.CANCELLED)
    assert jobs.get_job(db, t["job_id"])["cancel_requested_at"] is not None
    assert world.act("resume").status_code == 409
    e = world.get()
    assert e["counted_runs"] == 1 and e["report"]["comparisons"][0]["acceptance"] == "not finished"


def test_cancel_while_the_job_is_being_created(world, db):
    world.start()
    submit = world.driver.submit

    def slow(*args):
        job = submit(*args)
        world.act("cancel")
        return job

    world.driver.submit = slow
    world.driver.step()
    t = world.tries()[0]
    assert t["state"] == "interrupted" and jobs.get_job(db, t["job_id"])["cancel_requested_at"] is not None


def test_api_rate_limit_waits_without_pausing(world, db):
    world.start(mode="api", source="claude-api")
    supplier = db.execute("SELECT supplier FROM sources WHERE name = 'claude-api'").fetchone()["supplier"]
    metering.record_throttle(db, supplier, world.clock() + timedelta(seconds=30), None)
    world.driver.step()
    assert world.tries() == [] and world.get()["state"] == "running"
    world.clock.advance(31)
    world.driver.step()
    assert len(world.tries()) == 1


def test_driver_thread_survives_errors_and_stops(monkeypatch):
    monkeypatch.setattr(experiments, "STEP_S", 0.001)
    stop, calls = threading.Event(), []

    def conn_factory():
        calls.append(1)
        if len(calls) == 3:
            stop.set()
        raise RuntimeError("database gone")

    from swarm.api import utcnow
    experiments.Driver(conn_factory, None, utcnow).run_forever(stop)
    assert len(calls) == 3


# ---- API and CLI ----

@pytest.mark.parametrize("change,said", [
    ({"mode": "api"}, "only be used in a trial"), ({"source": "claude-api"}, "metered"), ({"source": "nope"}, "nope"),
    ({"mode": "x"}, "mode"), ({"strategies": [RESTARTED_SOLO]}, "at least two"), ({"strategies": ["a", "b"]}, "strategies"),
    ({"strategies": [RESTARTED_SOLO] * 2}, "at least two"), ({"repeats": 0}, "repeats"), ({"repeats": 400}, "repeats"),
    ({"task_paths": []}, "at least one task"), ({"name": " "}, "name"), ({"order_seed": -1}, "order_seed"),
    ({"max_sessions": 1, "strategies": [RESTARTED_SOLO, PLANNING]}, "max_sessions"), ({"cap_usd": "1000"}, "cap"),
])
def test_bad_experiments_are_refused(world, db, change, said):
    r = world.client.post("/experiments", json=world.body(**change))
    assert r.status_code == 400 and said in r.json()["detail"], r.text
    assert db.execute("SELECT count(*) AS n FROM experiments").fetchone()["n"] == 0


def test_the_same_task_twice_and_the_same_name_twice(world):
    root = str(world.tasks[0].root)
    assert world.client.post("/experiments", json=world.body(task_paths=[root, root])).status_code == 400
    world.start()
    assert world.client.post("/experiments", json=world.body()).status_code == 409


def test_dry_run_starts_nothing_and_default_limits_are_equal(world, db):
    plan = world.start(dry_run=True, strategies=None, cap_usd="2", ttl="20m")
    assert plan["id"] is None and plan["runs"] == 8 and plan["strategies"] == list(STRATEGIES)
    assert plan["cap_total_micros"] == 16_000_000 and plan["longest_s"] == 8 * 1200
    from swarm.strategies import default_max_sessions
    assert plan["max_sessions"] == max(default_max_sessions(s, t.defaults.max_sessions)
                                       for s in STRATEGIES for t in world.tasks)
    assert db.execute("SELECT count(*) AS n FROM experiments").fetchone()["n"] == 0
    assert ADAPTIVE in plan["strategies"]


def test_unknown_experiments_and_access(world, make_client):  # noqa: F811
    assert world.client.get("/experiments/nope").status_code == 404
    assert world.client.get(f"/experiments/{uuid4()}").status_code == 404
    world.start()
    assert world.act("explode").status_code == 404
    assert make_client(authed=False).get("/experiments").status_code == 401


def test_cli(world, home, monkeypatch, make_client):  # noqa: F811
    monkeypatch.setenv("SWARM_HOME", str(home))
    monkeypatch.setattr(cli, "http_client", lambda: make_client(authed=False))
    roots = [t.root for t in world.tasks]
    args = ["experiment", "start", *roots, "--source", "claude", "--name", "e1", "--strategy", RESTARTED_SOLO,
            "--strategy", INDEPENDENT]
    refused = swarm_cli(*args)
    assert refused.exit_code == 1 and "only be used in a trial" in refused.output
    asked = swarm_cli(*args, "--trial")                 # no answer: nothing starts
    assert asked.exit_code == 1 and "4 runs" in asked.output and "TRIAL" in asked.output
    assert world.client.get("/experiments").json() == {"experiments": []}
    trivial = Path(roots[0]).parent / cli.SETUP_TASK            # as tasks/* gives it
    trivial.mkdir()
    noted = swarm_cli("experiment", "start", str(trivial), *args[2:], "--trial")
    assert "first-check is left out" in noted.output and "4 runs" in noted.output
    assert swarm_cli(*args, "--trial", "--yes").exit_code == 0
    assert "0/4 runs" in swarm_cli("experiment", "list").output
    assert "paused" in swarm_cli("experiment", "pause", "e1").output
    assert "resume e1" in swarm_cli("experiment", "show", "e1").output
    swarm_cli("experiment", "resume", "e1")
    world.go()
    shown = swarm_cli("experiment", "show", "e1")
    assert shown.exit_code == 0, shown.output
    for text in ("e1: done, 4 of 4 runs", "TRIAL", "2/2", "inconclusive", "no interval or verdict is given below 10", "~$"):
        assert text in shown.output, shown.output
    assert UUID(json.loads(swarm_cli("experiment", "show", "e1", "--json").output)["id"])
    assert swarm_cli("experiment", "cancel", "e1").exit_code == 1

    api = swarm_cli(*[a if a not in ("claude", "e1") else {"claude": "claude-api", "e1": "e2"}[a] for a in args])
    assert "at most $" in api.output and "TRIAL" not in api.output
