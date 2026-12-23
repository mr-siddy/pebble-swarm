"""Experiments: the same tasks run once per strategy (and repeat), compared fairly.

An experiment is a fixed schedule of ordinary jobs. The Driver, a thread of swarmd, starts them one
at a time through the normal submission code, only while no other job is open, so runs do not
compete with each other for sessions or CPU. Everything it needs is in the database: after a
restart it carries on.

Fairness. All runs of an experiment use one source (so one model), and all strategies get the same
cap, deadline and session limit for a task. Order is random: tasks within a repeat, strategies
within a task. Each run's job is pinned when the experiment is created (`experiment_runs.spec`); if
the task, source, prices or limits changed since, the experiment pauses instead of mixing setups.

Modes. `trial` runs on a subscription, `api` on metered sources; one experiment is never both.

What counts. A run counts whatever its result, unless something other than its strategy disturbed
it: a usage limit or lost login, swarmd restarting, the computer sleeping, a broken grader or
baseline, no agent session working at all, or its job being cancelled by hand. Then the try is
`interrupted` and the run starts again from scratch later. Whether a try is interrupted never
depends on whether it was accepted. Faults that would hit the next run too pause the experiment
until `resume`.
"""
from __future__ import annotations

import logging
import random
import threading
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import jobs, metering, sources

log = logging.getLogger("swarm.experiments")

TRIAL, API = "trial", "api"
MODES = (TRIAL, API)
MAX_RUNS = 1_000
STEP_S = 2.0
STALL = timedelta(seconds=120)          # no step for this long: the computer slept, or swarmd hung

BY_USER = "paused by you"
RESTARTED = "swarmd restarted during the run"
SLEPT = "the computer slept or swarmd stalled during the run"
CANCELLED = "the experiment was cancelled"
SOURCE_FAULTS = {sources.USAGE_LIMIT: "the subscription's usage limit was reached",
                 sources.LOGIN_EXPIRED: "the subscription's login has expired"}
JOB_FAULTS = {"baseline_failed": "the task's own baseline does not work",
              "baseline_error": "the task's baseline could not be run",
              "grader_unavailable": "the grader was not available",
              "task_unavailable": "the task folder could not be read",
              "task_changed": "the task folder changed during the run"}


class ExperimentError(ValueError):
    pass


class ExperimentConflict(Exception):
    pass


class CannotStart(Exception):
    """This run cannot be started as planned; the experiment pauses with this message."""


def schedule(tasks: list[str], strategies: Iterable[str], repeats: int, seed: int) -> list[tuple[str, int, str]]:
    """(task, repeat, strategy) in run order. Whole repeats come one after another, and a task's
    strategies run next to each other, so an experiment stopped early is still balanced."""
    rng = random.Random(seed)
    out = []
    for repeat in range(1, repeats + 1):
        for task in rng.sample(tasks, len(tasks)):
            names = list(strategies)
            rng.shuffle(names)
            out += [(task, repeat, s) for s in names]
    return out


def pinned(spec: jobs.JobSpec) -> dict[str, Any]:
    """What must stay the same between planning a run and starting it."""
    d = asdict(spec)
    del d["deadline"], d["idempotency_key"]
    return d


def create(conn: psycopg.Connection, *, name: str, mode: str, source: sources.Source, strategies: list[str],
           repeats: int, seed: int, runs: list[tuple[str, int, str, dict, jobs.JobSpec]]) -> UUID:
    """`runs`: (task path, repeat, strategy, submit request, planned job) in run order."""
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO experiments (name, mode, source, model, strategies, repeats, order_seed) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (name) DO NOTHING RETURNING id",
            (name, mode, source.name, source.model, strategies, repeats, seed)).fetchone()
        if row is None:
            raise ExperimentConflict(f"there is already an experiment named {name!r}")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO experiment_runs (experiment_id, position, task_path, repeat, strategy, request, spec) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(row["id"], i, task, repeat, strategy, Jsonb(request), Jsonb(pinned(spec)))
                 for i, (task, repeat, strategy, request, spec) in enumerate(runs, 1)])
    return row["id"]


def get(conn: psycopg.Connection, experiment_id: UUID) -> dict | None:
    return conn.execute("SELECT * FROM experiments WHERE id = %s", (experiment_id,)).fetchone()


def _change(conn: psycopg.Connection, experiment_id: UUID, allowed: tuple[str, ...], state: str,
            reason: str | None = None) -> None:
    row = conn.execute(
        "UPDATE experiments SET state = %s, pause_reason = %s, "
        "ended_at = CASE WHEN %s IN ('done', 'cancelled') THEN now() END "
        "WHERE id = %s AND state = ANY(%s) RETURNING id",
        (state, reason, state, experiment_id, list(allowed))).fetchone()
    if row is None:
        raise ExperimentConflict(f"the experiment is {get(conn, experiment_id)['state']}")


def pause(conn: psycopg.Connection, experiment_id: UUID) -> None:
    """Start no more runs. The one in progress finishes and counts."""
    _change(conn, experiment_id, ("running",), "paused", BY_USER)


def resume(conn: psycopg.Connection, experiment_id: UUID) -> None:
    _change(conn, experiment_id, ("paused",), "running")


def cancel(conn: psycopg.Connection, experiment_id: UUID, now: datetime) -> None:
    with conn.transaction():
        _change(conn, experiment_id, ("running", "paused"), "cancelled")
        t = _running_try(conn)
        if t is not None and t["experiment_id"] == experiment_id:
            _interrupt(conn, t, CANCELLED, now, pause=False)


def _key(run_id: UUID, n: int) -> str:
    return f"experiment-{run_id}-{n}"


def _running_try(conn: psycopg.Connection) -> dict | None:
    return conn.execute(
        "SELECT t.run_id, t.try, t.job_id, r.experiment_id, r.request, r.spec "
        "FROM experiment_tries t JOIN experiment_runs r ON r.id = t.run_id WHERE t.state = 'running'").fetchone()


def _finish(conn: psycopg.Connection, t: dict, state: str, reason: str | None = None) -> bool:
    return conn.execute(
        "UPDATE experiment_tries SET state = %s, reason = %s WHERE run_id = %s AND try = %s AND state = 'running'",
        (state, reason, t["run_id"], t["try"])).rowcount == 1


def _interrupt(conn: psycopg.Connection, t: dict, reason: str, now: datetime, *, pause: bool) -> None:
    with conn.transaction():
        if not _finish(conn, t, "interrupted", reason):
            return
        if pause:
            conn.execute("UPDATE experiments SET state = 'paused', pause_reason = %s "
                         "WHERE id = %s AND state = 'running'", (reason, t["experiment_id"]))
        job = conn.execute("SELECT id FROM jobs WHERE id = %s OR idempotency_key = %s",
                           (t["job_id"], _key(t["run_id"], t["try"]))).fetchone()
        if job is not None:
            conn.execute("UPDATE experiment_tries SET job_id = %s WHERE run_id = %s AND try = %s",
                         (job["id"], t["run_id"], t["try"]))
            jobs.request_cancel(conn, job["id"], now)
    log.warning("experiment %s: run repeated later: %s", t["experiment_id"], reason)


def _source_fault(conn: psycopg.Connection, job_id: UUID) -> str | None:
    row = conn.execute("SELECT result->>'ended_by' AS why FROM attempts WHERE job_id = %s "
                       "AND result->>'ended_by' = ANY(%s) LIMIT 1", (job_id, list(SOURCE_FAULTS))).fetchone()
    return SOURCE_FAULTS[row["why"]] if row else None


def _agent_worked(conn: psycopg.Connection, job_id: UUID) -> bool:
    """Did any session get as far as the model? False means a broken setup (wrong model name, no
    network, a CLI that does not start), which says nothing about the strategy."""
    return conn.execute(
        """
        SELECT 1 FROM attempts a JOIN tasks t ON t.id = a.task_id
        WHERE a.job_id = %s AND t.kind = 'explore'
          AND (a.output_digest <> '' OR a.result->>'ended_by' IN ('timeout', 'idle')
               OR a.result->>'cli_ok' = 'true'
               OR EXISTS (SELECT 1 FROM usage_events u WHERE u.attempt_id = a.id
                          AND u.output_tokens > 0 AND NOT u.estimated))
        LIMIT 1
        """, (job_id,)).fetchone() is not None


class Driver:
    """`submit(request, spec, key)` creates the job, or raises CannotStart."""

    def __init__(self, conn_factory: Callable[[], psycopg.Connection],
                 submit: Callable[[dict, dict, str], UUID], clock: Callable[[], datetime]) -> None:
        self.conn_factory = conn_factory
        self.submit = submit
        self.clock = clock
        self._last: datetime | None = None

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001 - keep going; the next step retries
                log.exception("experiment step failed")
            stop.wait(STEP_S)

    def step(self) -> None:
        now = self.clock()
        disturbed = RESTARTED if self._last is None else SLEPT if now - self._last > STALL else None
        with self.conn_factory() as conn:
            t = _running_try(conn)
            if t is None:
                self._start_next(conn, now)
            elif disturbed:
                _interrupt(conn, t, disturbed, now, pause=False)
            elif t["job_id"] is None:       # submitting it failed half-way: same key, same job
                self._submit(conn, t, now)
            else:
                self._follow(conn, t, now)
        self._last = self.clock()     # only a step that worked; a slow step is not a stall

    def _follow(self, conn: psycopg.Connection, t: dict, now: datetime) -> None:
        job = jobs.get_job(conn, t["job_id"])
        fault = _source_fault(conn, job["id"])
        if fault is None and job["state"] == "closed":
            if job["outcome"] == "cancelled":
                fault = "its job was cancelled"
            else:
                fault = JOB_FAULTS.get(job["outcome"]) or JOB_FAULTS.get(job["outcome_reason"])
            if fault is None and not _agent_worked(conn, job["id"]):
                fault = "no agent session worked; see the job for the error"
        if fault is not None:
            _interrupt(conn, t, fault, now, pause=True)
        elif job["state"] == "closed":
            _finish(conn, t, "counted")

    def _start_next(self, conn: psycopg.Connection, now: datetime) -> None:
        e = conn.execute("SELECT * FROM experiments WHERE state = 'running' ORDER BY created_at, id LIMIT 1").fetchone()
        if e is None:
            return
        run = conn.execute(
            """
            SELECT r.id AS run_id, r.experiment_id, r.request, r.spec, NULL AS job_id,
                   1 + (SELECT count(*) FROM experiment_tries t WHERE t.run_id = r.id) AS try
            FROM experiment_runs r WHERE r.experiment_id = %s AND NOT EXISTS (
                SELECT 1 FROM experiment_tries t WHERE t.run_id = r.id AND t.state = 'counted')
            ORDER BY r.position LIMIT 1
            """, (e["id"],)).fetchone()
        if run is None:
            _change(conn, e["id"], ("running",), "done")
            log.info("experiment %s: done", e["name"])
            return
        if conn.execute("SELECT 1 FROM jobs WHERE state <> 'closed' LIMIT 1").fetchone() is not None:
            return
        if metering.throttled_until(conn, run["spec"]["settings"]["sources"][0]["supplier"], now) is not None:
            if e["mode"] == TRIAL:       # an API rate limit passes by itself; a plan's limit takes hours
                _change(conn, e["id"], ("running",), "paused", "the subscription is blocked: usage limit or login")
            return
        with conn.transaction():         # not if it was paused or cancelled a moment ago
            if conn.execute("SELECT 1 FROM experiments WHERE id = %s AND state = 'running' FOR UPDATE",
                            (e["id"],)).fetchone() is None:
                return
            conn.execute("INSERT INTO experiment_tries (run_id, try) VALUES (%s, %s)", (run["run_id"], run["try"]))
        self._submit(conn, run, now)

    def _submit(self, conn: psycopg.Connection, t: dict, now: datetime) -> None:
        try:
            job_id = self.submit(t["request"], t["spec"], _key(t["run_id"], t["try"]))
        except CannotStart as e:
            _interrupt(conn, t, f"the run could not be started: {e}", now, pause=True)
            return
        with conn.transaction():
            conn.execute("UPDATE experiment_tries SET job_id = %s WHERE run_id = %s AND try = %s",
                         (job_id, t["run_id"], t["try"]))
            still = conn.execute("SELECT state FROM experiment_tries WHERE run_id = %s AND try = %s",
                                 (t["run_id"], t["try"])).fetchone()["state"]
            if still != "running":       # cancelled while the job was being created
                jobs.request_cancel(conn, job_id, now)
