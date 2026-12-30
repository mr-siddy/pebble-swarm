"""The job runner: a step function over database state.

`Runner.step()` advances every active job by at most one transition. Everything needed for
correctness is in the database; the in-memory state is only the work this process has in
flight: session threads and background checks (baseline, screen, final grade). After a crash,
`recover()` fences every running attempt and removes its container; the strategy then retries
from the best screened artifact plus handoff (spec §9.2, §9.4).

One runner per database: the first `recover()` / `step()` takes a session-level Postgres
advisory lock (RUNNER_LOCK_KEY) on a dedicated connection held until `close()`. A second runner
raises RuntimeError("another swarmd is running") instead of fencing the first one's live work.

Threads. The step thread never runs Docker work longer than a container create/remove:
  * a session thread runs the container and then records its own outcome on its own database
    connection: patch/handoff objects + job_artifacts, shadow usage (owner_subscription),
    finish_session (CAS; orphan if fenced), release of its remaining hold. A busy step thread
    therefore never lets a finished session's lease lapse into an orphan.
  * checks (baseline, screen, final grade) run on background threads, as many as capacity.checks says;
    their results are applied transactionally by a later step. A final grade's worker renews the
    grade attempt's lease (GRADE_LEASE_S) every GRADE_RENEW_S, so a dead runner's grade attempt
    expires within minutes rather than hours.
  * the command of a note (swarm.findings) runs again on a thread of its own, one at a time and only while there is no
    check: no round waits for it, and what a restart cuts off is tried again or stays unproven.
  Every step also sweeps expired leases (leases.sweep). Its idle bound is the longest session
  timeout of any active job plus SWEEP_GRACE_S: live sessions renew their lease and enforce
  their own idle timeout (owner-subscription sessions record no DB progress), and grade workers
  record progress when they renew, so the sweep only catches attempts nobody is watching.

Transitions, first applicable wins (job state -> what `step` does):

  any       task folder unloadable / digest changed since submit (open, grading)
                                                 -> settling   (task_unavailable | task_changed;
                                                    cancelled if a cancel was requested)
  open      cancel requested                     -> settling   (reason "cancelled")
            now >= deadline                      -> settling   (reason "deadline_passed")
            running explore attempt with no thread in this process -> fence ("untracked")
            release the remaining hold of finished explore attempts (settled reservations)
            no baseline: install what the project needs (swarm.environment) and run it, in the background;
              apply it when done. 3 consecutive errors
                                                 -> settling   (reason "baseline_error")
            baseline not ok                      -> settling   (reason "baseline_failed")
            succeeded explore attempt, patch not screened for THIS job -> screen in the
              background, then record_evidence("screen") while the job is still open. A screen
              error is retried twice; the third error is stored as verdict "error:screen".
              While a screen is pending the strategy is not consulted.
            strategies.decide (the job's strategy; may ask for several sessions, one per step):
              Wait                               -> nothing
              Stop(r)                            -> settling   (reason r: no_candidate|cancelled)
              Freeze(d)                          -> grading + grade task for d, and the job's other
                                                    running sessions fenced ("superseded"), in one
                                                    transaction; then their containers removed
              WorkOrder (also a short one that wakes an agent to answer another, role reply)
                                                 -> explore task + dispatch (one transaction),
                                                    start the session thread (if sources.choose
                                                    finds a source and the computer has room for
                                                    another agent, swarm.capacity: else nothing,
                                                    ask again next step)
  grading   cancel requested                     -> settling   (reason "cancelled")
            final grade finished in the background -> in ONE transaction (job row locked first,
              then the grading charge): finish_session (grade persisted in attempts.result),
              record_evidence("final"), settling (reason = the final verdict). A grade error is a
              lost grade attempt.
            running grade attempt with no worker here (crashed run) -> fence it ("grade_lost")
            now >= deadline (not dispatched)     -> settling   (reason "deadline_passed")
            2 grade attempts lost                -> settling   (reason "grader_unavailable")
            1 lost                               -> release its hold, rehold_reserve(n), new grade task
            dispatch grade task (reserve moves onto the attempt), start the grade worker
  settling  fence running attempts, remove containers -> reconcile (wait if not done)
            -> release_all -> bill -> sign receipt (refused if the payload's verdict disagrees
            with the outcome) -> bundle -> settlement.close -> closed

Outcome (derived from the database, so a retry after a crash in `settling` gets the same one):
THIS job's succeeded grade attempt (attempts.result.grade, written in the same transaction as
grading -> settling): pass -> accepted, inconclusive or baseline_failed -> inconclusive, other ->
rejected (reason = the verdict). Else by outcome_reason: cancelled -> cancelled, baseline_failed or
baseline_error -> baseline_failed, grader_unavailable / task_unavailable / task_changed ->
inconclusive, deadline_passed -> inconclusive if a candidate was frozen or screened, else
no_candidate, no_candidate or answered -> no_candidate; else cancel requested -> cancelled, broken baseline ->
baseline_failed, otherwise no_candidate.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import (agents, attached, bill, capacity, chats, crew, environment, faults, findings, gate, jobs, leases, ledger, metering, orchestrator,
                   receipts, requirements, scheduler, session, settlement, sources, store, strategies, strategy, talk, team)
from swarm import grader as grader_mod
from swarm.agents import AGENT_IMAGE
from swarm.config import instance_id
from swarm.db import connect
from swarm.grader import Baseline, GradeResult, Stage
from swarm.objects import ObjectStore
from swarm.session import SessionResult, SessionSpec
from swarm.tasks import Task, load_task
from swarm.views import BaselineRecord, Freeze, Stop, Wait, WorkOrder

log = logging.getLogger("swarm.runner")

OWNER_NETWORK = "bridge"
RUNNER_LOCK_KEY = 0x5377_6172_6D64          # pg advisory lock: one runner per database
GRADE_LEASE_S = 300               # grade attempt lease, renewed by the grading worker
GRADE_RENEW_S = 60
SWEEP_GRACE_S = 300               # leases.sweep idle bound = max session timeout + this
MAX_GRADE_ATTEMPTS = 2
MAX_SCREEN_TRIES = 3              # a screen error is retried twice, then stored
MAX_BASELINE_ERRORS = 3           # consecutive baseline errors before baseline_error
MAX_ERRORS = 100                  # Runner.errors keeps the last MAX_ERRORS step failures
DEFAULT_IDLE_TIMEOUT_S = 600
DEFAULT_MAX_TURNS = 200
SUMMARY_CHARS = 4096
PLAN_CHARS = 40_000               # of the orchestrator's final message, which has everybody's tasks in it
ERROR_CHARS = 1000

# outcome_reason values written by this runner's set_state calls
R_CANCELLED = "cancelled"
R_BASELINE = "baseline_failed"
R_BASELINE_ERROR = "baseline_error"
R_NO_CANDIDATE = "no_candidate"
R_GRADER_UNAVAILABLE = "grader_unavailable"
R_DEADLINE = "deadline_passed"
R_TASK_UNAVAILABLE = "task_unavailable"
R_TASK_CHANGED = "task_changed"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def agent_container(attempt_id: UUID) -> str:
    """The container name session.run_session uses for an attempt."""
    return f"swarm-agent-{attempt_id.hex[:12]}"


@dataclass(frozen=True)
class RunnerConfig:
    database_url: str
    home: Path
    gateway_url: str
    network: str
    agent_image: str = AGENT_IMAGE
    poll_s: float = 15.0
    max_parallel_sessions: int | None = None    # None: as many as this computer has room for (swarm.capacity)
    owner_tokens: dict[str, str] = field(default_factory=dict)   # agent -> owner token
    # Unsettled gateway reservations older than this are charged at worst case (settlement).
    # Keep it above the gateway's request timeout; tests (the crash matrix) shorten it so a
    # reservation orphaned by a killed swarmd/gateway does not hold settlement for 11 minutes.
    stale_after_s: int = settlement.STALE_AFTER_S
    check_workers: int | None = None    # background baseline/screen/final-grade threads; None: by the computer


@dataclass
class _Running:
    future: Future
    job_id: UUID
    attempt_id: UUID
    epoch: int
    parent_digest: str | None
    owner: bool
    supplier: str                 # the provider whose prices shadow usage is shown at
    role: str = "work"
    source: str = ""
    throttle: str = ""            # connected subscription: the supplier key to block when it gives up
    handoff: str = ""             # the notes it was given
    usage: capacity.Usage = field(default_factory=capacity.Usage)
    started: float = field(default_factory=time.monotonic)
    member: team.Member | None = None      # the one of a project's agents whose turn it is
    resumed: bool = False                  # it went on with its conversation
    stop: threading.Event = field(default_factory=threading.Event)
    use: crew.Use = crew.Use("")            # the model it runs with, and who chose it


@dataclass
class _Check:
    future: Future
    job_id: UUID
    kind: str                     # baseline | screen | grade
    digest: str | None = None
    attempt_id: UUID | None = None
    epoch: int | None = None


def _spawn(name: str, fn: Callable[..., Any], *args: Any) -> Future:
    """Run fn(*args) on a new daemon thread; the Future carries its result or exception
    (FaultInjected included). Daemon threads never hold up interpreter exit."""
    f: Future = Future()

    def run() -> None:
        if not f.set_running_or_notify_cancel():
            return
        try:
            f.set_result(fn(*args))
        except BaseException as e:  # noqa: BLE001 - handed to the step thread
            f.set_exception(e)

    threading.Thread(target=run, name=name, daemon=True).start()
    return f


# ---- GradeResult (de)serialisation: what the receipt needs, never private_log ----

def grade_to_json(g: GradeResult) -> dict[str, Any]:
    return {"mode": g.mode, "verdict": g.verdict, "evaluator_version": g.evaluator_version,
            "stages": [{"name": s.name, "ok": s.ok, "detail": receipts.jsonable(s.detail)} for s in g.stages],
            "private_detail": receipts.jsonable(g.private_detail)}


def grade_from_json(d: dict[str, Any]) -> GradeResult:
    return GradeResult(mode=d["mode"], verdict=d["verdict"],
                       stages=tuple(Stage(s["name"], s["ok"], s["detail"]) for s in d["stages"]),
                       evaluator_version=d["evaluator_version"], private_log="",
                       private_detail=d.get("private_detail") or {})


def public_metrics(g: GradeResult) -> dict[str, Any]:
    """Evidence metrics: {stage name: public stage detail} (what strategy reads)."""
    return {s.name: receipts.jsonable(s.detail) for s in g.stages}


def final_outcome(verdict: str) -> str:
    if verdict == "pass":
        return "accepted"
    if verdict in ("inconclusive", "baseline_failed"):   # the grader could not decide
        return "inconclusive"
    return "rejected"


class Runner:
    def __init__(self, config: RunnerConfig, sandbox, grader, objects: ObjectStore, key,
                 clock: Callable[[], datetime] = utcnow,
                 session_fn: Callable[..., SessionResult] = session.run_session,
                 room: capacity.Capacity | None = None) -> None:
        """`room` says how busy the computer is; without it at most two sessions run at once."""
        self.config = config
        self.sandbox = sandbox
        self.grader = grader
        self.objects = objects
        self.key = key
        self.clock = clock
        self.session_fn = session_fn
        self.room = room
        self._waiting: str | None = None       # why no further session starts now, as last logged
        self._project_bytes: dict[UUID, int] = {}
        self.instance = instance_id(config.home, config.database_url)
        self.envs = environment.Environments(sandbox, config.database_url, self.instance, clock)
        self.conn = connect(config.database_url)
        self._lock_conn: psycopg.Connection | None = None
        self._closed = threading.Event()
        self._sessions: dict[UUID, _Running] = {}
        self._checks: dict[tuple, _Check] = {}
        self._note: Future | None = None       # a command of swarm.findings that runs again now
        self._notes_tried: set[int] = set()    # those of this process, also if that did not work
        self._tasks: dict[UUID, Task] = {}
        self._task_problems: dict[UUID, str] = {}
        self._baseline_errors: dict[UUID, int] = {}
        self._active: set[UUID] = set()
        self._wake = threading.Event()
        self.errors: list[tuple[UUID, BaseException]] = []   # last MAX_ERRORS per-job step failures

    # ---- lifecycle ----

    def close(self) -> None:
        """Stop: no more recording by this runner's threads, release the runner lock. Threads
        still running (a session container, a grade) finish on their own and record nothing."""
        self._closed.set()
        self.conn.close()
        if self._lock_conn is not None:
            self._lock_conn.close()
            self._lock_conn = None

    def _take_lock(self) -> None:
        if self._lock_conn is not None:
            return
        conn = connect(self.config.database_url)
        try:
            got = conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (RUNNER_LOCK_KEY,)).fetchone()["ok"]
        except BaseException:
            conn.close()
            raise
        if not got:
            conn.close()
            raise RuntimeError("another swarmd is running")
        self._lock_conn = conn

    def recover(self) -> None:
        """Fence every running attempt this process does not own and remove its container
        (spec §9.4). Explore retries restart from the best screened artifact;
        a lost grade attempt is re-held and retried by the grading step. Raises RuntimeError if
        another runner holds the database."""
        self._take_lock()
        for a in store.running_attempts(self.conn):
            if self._owned(a["id"]):
                continue
            leases.fence(self.conn, a["id"], "recovered")
            self._remove_container(a["id"], a["kind"])

    def _owned(self, attempt_id: UUID) -> bool:
        return attempt_id in self._sessions or any(c.attempt_id == attempt_id for c in self._checks.values())

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                changed = self.step()
            except faults.FaultInjected:
                raise
            except Exception:  # noqa: BLE001 - keep the daemon alive; the next step retries
                log.exception("runner step failed")
                changed = False
            if not changed:
                self._wake.wait(self.config.poll_s)
                self._wake.clear()

    def step(self) -> bool:
        """Advance every active job by at most one transition. True if anything changed."""
        self._take_lock()
        changed = self._collect_sessions()
        changed |= self._sweep()
        active = store.active_jobs(self.conn)
        self._active = set(active)
        self._drop_checks_of_inactive_jobs()
        # fewest running sessions first: a job with parallel sessions never starves the others
        for job_id in sorted(active, key=self._sessions_of):
            try:
                changed |= self._step_job(job_id)
            except faults.FaultInjected:
                raise
            except Exception as e:  # noqa: BLE001 - one broken job must not stop the others
                log.exception("job %s: step failed", job_id)
                self._error(job_id, e)
        try:
            self._note_step()
        except Exception:  # noqa: BLE001 - only the log goes without
            log.exception("a note could not be looked at")
        return changed

    def _note_step(self) -> None:
        """See whether what an agent noted can be shown again: one command at a time, and only while no check needs the computer."""
        if self._note is not None and not self._note.done() or self._in_flight():
            return
        if self._note is not None and (e := self._note.exception()):
            log.warning("the command of a note could not be run again: %r", e)
        self._note = None
        note = findings.due(self.conn, self._notes_tried)
        if note is None:
            return
        self._notes_tried.add(note["id"])
        task = self._load_task(store.job_row(self.conn, note["job_id"]))[0]
        if task is None:
            self._wake.set()        # for the next one
            return
        self._note = _spawn("swarm-note", self._run_note, note, task)
        self._note.add_done_callback(lambda _f: self._wake.set())

    def _run_note(self, note: dict, task: Task) -> None:
        patch, repo = self.objects.get(note["patch"]) if note["patch"] else b"", grader_mod.repo_path(task)
        made = gate.build_candidate(repo, task.base_commit, patch, task.allowed_paths, task.protected)
        env = self._agents_env(note["job_id"], task, made.archive) if made.ok else None
        ended = self.grader.run_again(task, patch, note["ran"], findings.RUN_S, **({"env": env} if env else {}))
        files = chats.contents(repo, chats.commit_patch(repo, task.base_commit, patch) if patch.strip() else task.base_commit)
        if self._closed.is_set():
            return
        with connect(self.config.database_url) as conn:
            findings.tried(conn, note, ended, files, self.clock())

    def _error(self, job_id: UUID, e: BaseException) -> None:
        self.errors.append((job_id, e))
        del self.errors[:-MAX_ERRORS]

    def _sweep(self) -> bool:
        """Fence attempts whose lease expired (or with no recorded progress for longer than any
        session may run): nobody is renewing them."""
        rows = self.conn.execute(
            "SELECT settings FROM jobs WHERE state <> 'closed'").fetchall()
        longest = max([int((r["settings"] or {}).get("session_timeout_s", 0) or 0) for r in rows] + [0])
        idle = max(longest, DEFAULT_IDLE_TIMEOUT_S) + SWEEP_GRACE_S
        fenced = leases.sweep(self.conn, self.clock(), idle_timeout_s=idle)
        for aid in fenced:
            log.warning("attempt %s: lease expired, fenced", aid)
        return bool(fenced)

    # ---- per job ----

    def _load_task(self, job: dict) -> tuple[Task | None, str | None]:
        """(task, None), or (None, task_unavailable | task_changed). Cached per job."""
        job_id = job["id"]
        if job_id in self._tasks:
            return self._tasks[job_id], None
        if job_id in self._task_problems:
            return None, self._task_problems[job_id]
        try:
            if not job.get("task_path"):
                raise ValueError(f"job {job_id} has no task_path")
            task = load_task(Path(job["task_path"]))
        except Exception:  # noqa: BLE001 - an unloadable task settles the job, never wedges it
            log.warning("job %s: task folder cannot be loaded", job_id, exc_info=True)
            self._task_problems[job_id] = R_TASK_UNAVAILABLE
            return None, R_TASK_UNAVAILABLE
        if task.digest != job["task_digest"]:
            log.warning("job %s: task folder changed since submit (digest %s, job has %s)",
                        job_id, task.digest, job["task_digest"])
            self._task_problems[job_id] = R_TASK_CHANGED
            return None, R_TASK_CHANGED
        self._tasks[job_id] = task
        return task, None

    def _step_job(self, job_id: UUID) -> bool:
        job = store.job_row(self.conn, job_id)
        if job["state"] == "closed":
            return False
        task, problem = self._load_task(job)
        if task is None and job["state"] in ("open", "grading"):
            reason = R_CANCELLED if job["cancel_requested_at"] is not None else problem
            return store.set_state(self.conn, job_id, job["state"], "settling", reason=reason)
        if job["state"] == "open":
            return self._step_open(job, task)
        if job["state"] == "grading":
            return self._step_grading(job, task)
        if job["state"] == "settling":
            return self._step_settling(job, task)
        return False

    # ---- background checks ----

    def _in_flight(self) -> int:
        return sum(1 for c in self._checks.values() if not c.future.done())

    def _check_workers(self) -> int:
        if self.config.check_workers is not None:
            return max(1, self.config.check_workers)
        return capacity.checks(self.room.host() if self.room is not None else None)

    def _submit_check(self, key: tuple, check_fn: Callable[[], Any], **kw: Any) -> bool:
        """Start a background check unless all check workers are busy. True if started."""
        if self._in_flight() >= self._check_workers():
            return False
        future = _spawn(f"swarm-{key[0]}", check_fn)
        future.add_done_callback(lambda _f: self._wake.set())
        self._checks[key] = _Check(future, key[1], key[0], **kw)
        return True

    def _done_check(self, key: tuple) -> _Check | None:
        c = self._checks.get(key)
        if c is not None and c.future.done():
            del self._checks[key]
            return c
        return None

    def _drop_checks_of_inactive_jobs(self) -> None:
        for key, c in list(self._checks.items()):
            if c.future.done() and c.job_id not in self._active:
                del self._checks[key]

    def _drop_done_checks(self, job_id: UUID) -> None:
        for key, c in list(self._checks.items()):
            if c.job_id == job_id and c.future.done():
                del self._checks[key]
                if isinstance(c.future.exception(), faults.FaultInjected):
                    raise c.future.exception()

    @staticmethod
    def _result(c: _Check) -> tuple[Any, BaseException | None]:
        exc = c.future.exception()
        if isinstance(exc, faults.FaultInjected):
            raise exc
        return (None, exc) if exc is not None else (c.future.result(), None)

    # ---- open: baseline and exploration ----

    def _step_open(self, job: dict, task: Task) -> bool:
        job_id = job["id"]
        if job["cancel_requested_at"] is not None:
            return store.set_state(self.conn, job_id, "open", "settling", reason=R_CANCELLED)
        now = self.clock()
        if now >= job["deadline"]:
            return store.set_state(self.conn, job_id, "open", "settling", reason=R_DEADLINE)
        changed = self._fence_untracked(job_id)
        changed |= self._release_finished_holds(job_id)
        if changed:
            return True
        rec = store.baseline(self.conn, job_id)
        if rec is None:
            if self._baseline_step(job_id, task):
                return True
            if job["strategy"] != orchestrator.ORCHESTRATED:     # its orchestrator only reads: it need not wait for this
                return False
        elif not rec.ok:
            return store.set_state(self.conn, job_id, "open", "settling", reason=R_BASELINE)
        screening = self._screen_step(job_id, task)
        if screening is not None:
            return screening

        view = store.build_view(self.conn, job_id, task, now, objects=self.objects)
        if any(s.patch_digest is not None and s.screen_verdict is None for s in view.sessions):
            return True   # a session thread recorded a patch after the screen check: screen it first
        if view.swarm is not None and not view.sessions and self.room is not None:      # for the orchestrator to know
            view = replace(view, swarm=replace(view.swarm, room=self.room.more(capacity.learned(self.conn))))
        if job["plan"] is None and view.swarm is not None and view.strategy == orchestrator.ORCHESTRATED and (plan := orchestrator.agreed(view)):
            requirements.keep(self.conn, job_id, plan)
        while True:
            decision = strategies.decide(view, grade_margin_s=strategy.GRADE_MARGIN_S, min_hold_micros=strategy.MIN_HOLD_MICROS)
            if not isinstance(decision, WorkOrder):
                break
            member = team.get(self.conn, decision.agent) if decision.agent else None
            busy = member is not None and any(r.member and r.member.id == member.id and not r.future.done() for r in self._sessions.values())
            source = None if busy else self._source_for(job, view, decision, member if decision.nth is None else None, now)      # busy: its last turn is still being put away
            if source is not None:
                break
            if decision.role == "reply":
                view = replace(view, held=view.held | {decision.agent})         # no work waits for this
                continue
            place = (decision.wave, decision.lane)
            if place in view.waiting:
                return False
            view = replace(view, waiting=view.waiting | {place})        # nobody else has to wait because this one does
        if view.waiting and not isinstance(decision, WorkOrder):
            return False   # a source is busy, or every source is blocked: ask again later
        if isinstance(decision, Wait):
            return False
        if isinstance(decision, Stop):
            return store.set_state(self.conn, job_id, "open", "settling", reason=decision.reason)
        if isinstance(decision, Freeze):
            return self._freeze(job_id, decision.digest)
        assert isinstance(decision, WorkOrder)
        project = self._project(job_id, task)
        need = capacity.learned(self.conn, source.name) + int(project * capacity.COPY)
        why = self._why_not(need)
        if why != self._waiting:
            self._waiting = why
            if why:
                log.info("job %s: its next agent waits: %s", job_id, why)
        if why:
            return False
        size = capacity.container(self.room.host() if self.room is not None else None, project, need)
        return self._start_session(job, task, view, decision, source, now, size, capacity.Usage(need=need), member)

    def _source_for(self, job: dict, view, order: WorkOrder, member: team.Member | None, now: datetime) -> sources.JobSource | None:
        available = sources.job_sources(job)
        blocked, running = sources.blocked_names(self.conn, available, now), self._sessions_by_source()
        if order.role == "reply":       # only with the login its conversation is with: with another one it would remember nothing
            return next((s for s in available if s.name == member.source and s.name not in blocked and not sources.busy(s, running)), None)
        role = "work" if order.role == "route" else order.role
        chat_id = self._chat(job["id"]) if view.swarm is not None else None
        at = {s.name: crew.kind_of(s) for s in available}
        on = self._own_pick(chat_id, member, order).on if chat_id is not None else ""
        if on not in at.values():
            on = "" if member else order.want.on
        if member is not None and member.source and (not on or at.get(member.source) == on):
            return sources.of_agent(available, member.source, blocked, running)
        turn = order.lane + order.wave
        if view.swarm is not None and view.strategy == orchestrator.ORCHESTRATED and order.role == "work" and order.other_than is None:
            turn = sum(m.kind == team.WORKER for m in team.of_chat(self.conn, chat_id, retired=True))     # in turn, over all rounds
        if on:
            return sources.of_kind(available, on, role, turn, blocked, running)
        return sources.choose(available, role, turn, blocked, running, other_than=order.other_than)

    def _own_pick(self, chat_id: UUID, member: team.Member | None, order: WorkOrder) -> crew.Want:
        """What the person chose for this very agent."""
        return crew.want(team.picks(self.conn, chat_id).get(crew.ORCHESTRATOR)) if self._boss(member, order) else member.pick if member else crew.Want()

    @staticmethod
    def _boss(member: team.Member | None, order: WorkOrder) -> bool:
        return order.role == "route" or member is not None and member.kind == team.ORCHESTRATOR

    def _chat(self, job_id: UUID) -> UUID | None:
        r = self.conn.execute("SELECT chat_id FROM chat_messages WHERE job_id = %s", (job_id,)).fetchone()
        return r["chat_id"] if r else None

    def _project(self, job_id: UUID, task: Task) -> int:
        if job_id not in self._project_bytes:
            self._project_bytes[job_id] = gate.tree_bytes(grader_mod.repo_path(task), task.base_commit)
        return self._project_bytes[job_id]

    def _why_not(self, need: int) -> str | None:
        """Why no further session may start now; None if one may."""
        limit = self.config.max_parallel_sessions
        if limit is None and self.room is None:
            limit = 2
        if limit is not None and self._busy_sessions() >= limit:
            return f"{limit} agents are working, the most allowed at once"
        if self.room is None:
            return None
        running = [r for r in self._sessions.values() if not r.future.done()]
        new = sum(time.monotonic() - r.started < capacity.SETTLING_S for r in running)
        return self.room.why_not(need, [r.usage for r in running], new)

    def _sessions_by_source(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self._sessions.values():
            if not r.future.done():
                out[r.source] = out.get(r.source, 0) + 1
        return out

    def _busy_sessions(self) -> int:
        """Session threads still running for jobs that are not closed (a stray thread of a
        closed job, fenced at settlement, does not hold a slot)."""
        return sum(1 for r in self._sessions.values() if not r.future.done() and r.job_id in self._active)

    def _sessions_of(self, job_id: UUID) -> int:
        return sum(1 for r in self._sessions.values() if r.job_id == job_id and not r.future.done())

    def _freeze(self, job_id: UUID, digest: str) -> bool:
        """Freeze the finalist and stop the job's other sessions: their output can no longer
        count, so they must not go on spending."""
        superseded = []
        with self.conn.transaction():
            if not store.set_state(self.conn, job_id, "open", "grading"):
                return False
            store.open_grade_task(self.conn, job_id, digest)
            for a in store.running_attempts(self.conn, job_id):
                if leases.fence(self.conn, a["id"], "superseded"):
                    self.conn.execute("UPDATE attempts SET result = %s WHERE id = %s",
                                      (Jsonb({"ended_by": "superseded", "cli_ok": False}), a["id"]))
                    superseded.append(a)
        faults.point("freeze")
        for a in superseded:
            self._let_go(a["id"], a["kind"])
        return True

    def _let_go(self, attempt_id: UUID, kind: str) -> None:
        """End a session whose output no longer counts. One of a project's agents first gets its conversation saved,
        by the thread that watches it; it can spend nothing more, because its lease is gone."""
        r = self._sessions.get(attempt_id)
        if r is not None and r.member is not None and not r.future.done():
            r.stop.set()
        else:
            self._remove_container(attempt_id, kind)

    def _baseline_step(self, job_id: UUID, task: Task) -> bool:
        key = ("baseline", job_id)
        if key not in self._checks:
            return self._submit_check(key, lambda: self._baseline(task, job_id))
        c = self._done_check(key)
        if c is None:
            return False
        rec, exc = self._result(c)
        if exc is not None:
            n = self._baseline_errors[job_id] = self._baseline_errors.get(job_id, 0) + 1
            log.warning("job %s: baseline failed (%d/%d): %r", job_id, n, MAX_BASELINE_ERRORS, exc)
            if n >= MAX_BASELINE_ERRORS:
                self._baseline_errors.pop(job_id, None)
                return store.set_state(self.conn, job_id, "open", "settling", reason=R_BASELINE_ERROR)
            return True
        self._baseline_errors.pop(job_id, None)
        store.record_baseline(self.conn, job_id, rec)
        return True

    def _screen_step(self, job_id: UUID, task: Task) -> bool | None:
        """None if every succeeded patch of the job is screened and no screen is pending;
        else whether anything changed (False: waiting for a screen)."""
        for key in [k for k, c in self._checks.items() if c.job_id == job_id and c.kind == "screen"]:
            c = self._done_check(key)
            if c is not None:
                self._apply_screen(job_id, task, c)
                return True
        pending = self._unscreened(job_id)
        started = False
        for digest in pending:
            key = ("screen", job_id, digest)
            if key in self._checks:
                continue
            rec = store.baseline(self.conn, job_id)
            base = (Baseline(rec.visible_tests, None, failed_ids=tuple(rec.detail.get("failed_ids") or ()),
                             failed_total=rec.detail.get("failed_total") or 0, checks=tuple(rec.detail.get("checks") or ()),
                             app=rec.detail.get("app"), generated=tuple(rec.detail.get("generated") or ()))
                    if rec is not None and rec.ok else None)
            patch = self.objects.get(digest)
            if not self._submit_check(key, lambda p=patch, b=base: self.grader.grade(task, p, "screen", baseline=b, **self._envs(job_id, task, p)),
                                      digest=digest):
                break   # no free check worker: wait (never decide on an unscreened patch)
            started = True
        if started:
            return True
        if pending or any(c.job_id == job_id and c.kind == "screen" for c in self._checks.values()):
            return False
        return None

    def _apply_screen(self, job_id: UUID, task: Task, c: _Check) -> None:
        g, exc = self._result(c)
        if exc is not None:
            tries = self._note_screen_error(job_id, c.digest)
            log.warning("job %s: screen of %s failed (%d/%d): %r", job_id, c.digest, tries, MAX_SCREEN_TRIES, exc)
            if tries < MAX_SCREEN_TRIES:
                return   # retried by a later step
            verdict, metrics = "error:screen", {"error": repr(exc)[:ERROR_CHARS]}
            version = grader_mod.evaluator_version(task, self._image_id(task))
        else:
            verdict, metrics, version = g.verdict, public_metrics(g), g.evaluator_version
        with self.conn.transaction():
            st = self.conn.execute("SELECT state FROM jobs WHERE id = %s FOR NO KEY UPDATE", (job_id,)).fetchone()
            if st["state"] != "open":
                return   # the job moved on while the screen ran: its result no longer matters
            store.record_evidence(self.conn, job_id, c.digest, "screen", verdict, metrics, version)
        faults.point("screen")

    def _note_screen_error(self, job_id: UUID, digest: str) -> int:
        """Count a screen error on the producing attempts' result; returns the count so far."""
        rows = self.conn.execute(
            """
            UPDATE attempts SET result = jsonb_set(COALESCE(result, '{}'), '{screen_errors}',
                   to_jsonb(COALESCE((result->>'screen_errors')::int, 0) + 1))
            WHERE job_id = %s AND output_digest = %s AND state = 'succeeded'
            RETURNING (result->>'screen_errors')::int AS n
            """, (job_id, digest)).fetchall()
        return max((r["n"] for r in rows), default=MAX_SCREEN_TRIES)

    # ---- sessions ----

    def _start_session(self, job: dict, task: Task, view, order: WorkOrder, source: sources.JobSource,
                       now: datetime, size: capacity.Size, usage: capacity.Usage, member: team.Member | None = None) -> bool:
        job_id = job["id"]
        if order.join:
            order = self._joined(job_id, task, order)
        chat_id = self._chat(job_id)
        use = crew.Use(source.model)
        faults.point("reserve")
        try:
            with self.conn.transaction():
                if chat_id is not None:
                    if member is None:
                        member = team.add(self.conn, chat_id, team.ORCHESTRATOR if order.role == "route" else team.WORKER, source.name, source.agent, order.nth)
                    elif order.fresh or (member.source, member.cli) != (source.name, source.agent):
                        member = team.move(self.conn, member.id, source.name, source.agent)
                    given = order.want.over(member.given)
                    if given != member.given and (given.model or given.effort):
                        team.give(self.conn, member.id, given)
                    team.own(self.conn, member, order.area)
                    use = crew.use(source, self._own_pick(chat_id, member, order), team.picks(self.conn, chat_id) if not self._boss(member, order) else {},
                                   given)
                task_id = jobs.add_task(self.conn, job_id, "explore", parent_digest=order.parent_digest, role=order.role, lane=order.lane,
                                        wave=order.wave, source=source.name, agent_id=member.id if member else None)
                self.conn.execute("UPDATE tasks SET told = %s WHERE id = %s",
                                  (Jsonb({"brief": order.brief, "notes_from": [str(i) for i in order.notes_from],
                                          **({"task": order.task} if order.task else {}),
                                          **({"handed": [{"agent": str(i), "about": about} for i, about in order.handed]} if order.handed else {}),
                                          **({"why": order.why} if order.why else {}),
                                          **({"model": use.model, "effort": use.effort, "by": use.by} if chat_id is not None else {}),
                                          **({"joins": list(order.join)} if order.join else {}),
                                          **{k: list(v) for k, v in (("area", order.area), ("requirements", order.requirements), ("after", order.after)) if v},
                                          **({"fresh": True} if order.fresh else {}),
                                          **({"answers": str(order.answers)} if order.answers else {})}), task_id))
                d = scheduler.dispatch(self.conn, task_id, source.supplier, order.hold_micros, now)
                if order.answers:
                    talk.woken(self.conn, order.answers, d.attempt_id, now)
        except scheduler.DispatchRefused as e:
            log.warning("job %s: explore dispatch refused (%s)", job_id, e.reason)
            if view.running_attempts:
                return False   # decide again once the sessions still running are done
            best = strategy.best_candidate(view)
            if best is not None:
                return self._freeze(job_id, best.patch_digest)
            return store.set_state(self.conn, job_id, "open", "settling", reason=R_NO_CANDIDATE)
        faults.point("dispatch_commit")

        owner = source.subscription
        login = sources.uses_login_volume(source)
        settings = job["settings"] or {}
        timeout_s = order.session_timeout_s or view.session_timeout_s
        resumed = member is not None and bool(member.session) and team.file(self.config.home, member).is_file()
        stop = threading.Event()
        try:
            model = use.model
            if not model:
                raise ValueError("job has no model")
            rate = None if owner else metering.load_rate(self.conn, job["rate_card_version"], source.supplier, model)
            run = agents.build_run(
                source.agent, source.auth_mode, order.again if resumed and order.again else order.prompt, model,
                gateway_url=None if owner else self.config.gateway_url,
                lease_token=None if owner else d.token,
                owner_token=self.config.owner_tokens.get(source.agent) if owner and not login else None,
                login=login, context_window=source.context_window,
                timeout_s=timeout_s, max_turns=int(settings.get("max_turns", DEFAULT_MAX_TURNS)),
                max_output_tokens=metering.output_limit(rate, order.hold_micros, agents.CLAUDE_MAX_OUTPUT_TOKENS),
                talk=agents.Talk(member.session if resumed else "") if member else None, effort=use.effort)
            spec = SessionSpec(
                task=task,
                parent_patch=self.objects.get(order.parent_digest) if order.parent_digest else b"",
                handoff=order.handoff, run=run, attempt_id=d.attempt_id,
                network=OWNER_NETWORK if owner else self.config.network,
                session_timeout_s=timeout_s,
                idle_timeout_s=int(settings.get("idle_timeout_s", DEFAULT_IDLE_TIMEOUT_S)),
                login_volume=sources.login_volume(self.instance, source.supplier) if login else None,
                size=size, usage=usage, stop=stop, env=(lambda tree: self._agents_env(job_id, task, tree)) if task.kind == "open" else None,
                talk=self._conversation(member, job_id, d.attempt_id, resumed, order) if member else None)
        except Exception as e:  # noqa: BLE001 - a session that cannot start is a lost session
            log.exception("job %s: cannot start session", job_id)
            self._fail_attempt(self.conn, d.attempt_id, "session_error", e)
            return True
        r = _Running(Future(), job_id, d.attempt_id, d.epoch, order.parent_digest, owner,
                     sources.PROVIDERS[source.agent], order.role, source.name, source.supplier if login else "", order.handoff, usage,
                     member=member, resumed=resumed, stop=stop, use=use)
        self._sessions[d.attempt_id] = r
        r.future = _spawn(f"swarm-session-{d.attempt_id.hex[:8]}", self._session_thread, r, spec)
        r.future.add_done_callback(lambda _f: self._wake.set())
        faults.point("container_start")
        return True

    def _conversation(self, member: team.Member, job_id: UUID, attempt_id: UUID, resumed: bool, order: WorkOrder) -> session.Conversation:
        names = [n for n in order.names if n != member.name]

        def told(conn: psycopg.Connection, message: str) -> None:       # a person's or an agent's: each knows its own
            team.told(conn, attempt_id, message, self.clock())
            talk.told(conn, attempt_id, message, self.clock())
        news = findings.News(attempt_id, order.about)
        return session.Conversation(
            team.file(self.config.home, member), resumed, dict(member.spent) if resumed else {},
            mail=lambda conn: team.mail(conn, attempt_id), told=told,
            files=attached.of_turn(self.conn, self.objects, member.chat_id, job_id), load=lambda m: attached.load(self.objects, [m]),
            say=talk.settings(names, session.OUTBOX, order.asker) if names or order.answers else None,
            sent=lambda conn, raw: findings.add(conn, attempt_id, raw, self.clock()) or talk.send(conn, attempt_id, raw, self.clock()),
            heard=lambda conn: talk.mail(conn, attempt_id) + news.mail(conn),
            note=findings.settings(session.OUTBOX, session.REPO) if order.log == "write" else None,
            log=(lambda conn, known: findings.copy(conn, member.chat_id, known)) if order.log else None)

    def _joined(self, job_id: UUID, task: Task, order: WorkOrder) -> WorkOrder:
        """Put several results together, as one patch that a session can start from."""
        patch, conflicts = chats.merged_patch(grader_mod.repo_path(task), task.base_commit, [self.objects.get(d) for d in order.join],
                                              [d and self.objects.get(d) for d in order.starts])
        digest = self.objects.put(patch)
        store.put_artifact(self.conn, job_id, digest, "patch", list(order.join), None)
        return replace(order, parent_digest=digest, prompt=orchestrator.with_conflicts(order.prompt, conflicts), again=orchestrator.with_conflicts(order.again, conflicts))

    def _session_thread(self, r: _Running, spec: SessionSpec) -> bool:
        """Run the session, then record its outcome on this thread's own connection.
        Returns whether the output was accepted (False: orphan, failed, or runner closed)."""
        try:
            res = self.session_fn(self.sandbox, self.config.database_url, spec, clock=self.clock,
                                  image=self.config.agent_image)
        except Exception as e:  # noqa: BLE001 - the session crashed: a lost session
            log.warning("job %s: session %s failed: %r", r.job_id, r.attempt_id, e)
            if self._closed.is_set():
                return False
            with connect(self.config.database_url) as conn:
                self._fail_attempt(conn, r.attempt_id, "session_error", e)
            return False
        faults.point("mid_session")
        if self._closed.is_set():
            return False   # this runner is gone (or "crashed"): recovery owns the attempt now
        with connect(self.config.database_url) as conn:
            return self._record_session(conn, r, res)

    def _record_session(self, conn: psycopg.Connection, r: _Running, res: SessionResult) -> bool:
        """Store a finished session's output; the CAS decides whether it counts (§9.3)."""
        now = self.clock()
        if r.member is not None:         # what was said is kept also if the rest does not count
            self._keep_conversation(conn, r, res)
        # a planner's code changes are never a candidate: only its plan (HANDOFF.md) is kept; the orchestrator
        # and one that answers another only read
        keep = r.role == "work" and bool(res.patch.strip())
        patch_digest = self.objects.put(res.patch) if keep else None
        handoff_digest = self.objects.put(res.handoff.encode()) if res.handoff and (r.handoff or r.role == "plan") else None
        if patch_digest is not None:
            store.put_artifact(conn, r.job_id, patch_digest, "patch",
                               [r.parent_digest] if r.parent_digest else [], r.attempt_id)
        if handoff_digest is not None:
            store.put_artifact(conn, r.job_id, handoff_digest, "handoff",
                               [patch_digest] if patch_digest else [], r.attempt_id)
        faults.point("artifacts")
        if r.owner:
            self._record_shadow(conn, r, res)
        result = {"ended_by": res.ended_by, "cli_ok": res.cli.ok, "exit_code": res.exit_code,
                  "duration_s": round(res.duration_s, 3), "summary": res.cli.summary[:PLAN_CHARS if r.role == "route" else SUMMARY_CHARS]}
        if res.left_out:
            result["left_out"] = res.left_out
        if res.environment:
            result["environment"] = res.environment
        if r.usage.programs:
            result["programs_bytes"] = r.usage.programs      # what the next sessions are planned with
        if patch_digest is None and sources.refused_model(res.cli, res.ended_by, res.exit_code):
            why = sources.MODEL_UNAVAILABLE if r.use.by == "orchestrator" else sources.MODEL_REFUSED     # that one tries another
            log.warning("source %s may not use the model %s", r.source, r.use.model)
            sources.refuse_model(conn, r.source, r.use.model)
            if r.member is not None and why == sources.MODEL_UNAVAILABLE:
                team.give(conn, r.member.id, crew.Want())
            with conn.transaction():
                leases.fence(conn, r.attempt_id, why)
                conn.execute("UPDATE attempts SET result = %s WHERE id = %s",
                             (Jsonb(result | {"ended_by": why, "error": res.cli.summary[:ERROR_CHARS]}), r.attempt_id))
            self._release_if_settled(conn, r.job_id, r.attempt_id, now)
            return False
        blocked = sources.block_reason(res.cli, res.ended_by, res.exit_code) if r.throttle else None
        if blocked:
            log.warning("source %s: %s; not used for %ds", r.source, blocked, sources.BLOCK_S)
            metering.record_throttle(conn, r.throttle, now + timedelta(seconds=sources.BLOCK_S), r.attempt_id)
            result["ended_by"] = blocked
            if patch_digest is None and (r.role != "plan" or res.handoff in ("", r.handoff)):
                with conn.transaction():   # it did nothing: a lost session, not an attempt that failed
                    leases.fence(conn, r.attempt_id, blocked)
                    conn.execute("UPDATE attempts SET result = %s WHERE id = %s", (Jsonb(result), r.attempt_id))
                self._release_if_settled(conn, r.job_id, r.attempt_id, now)
                return False
        # not for one that was only asked something: a question must not cost an agent what it remembers
        if r.resumed and r.role != "reply" and not res.cli.ok and not res.cli.usage_by_model and res.ended_by == "completed" and patch_digest is None:
            log.warning("session %s could not go on with its conversation: %s", r.attempt_id, res.cli.summary[:200])
            with conn.transaction():        # the next try starts a new one
                conn.execute("UPDATE agents SET session = '', spent = '{}' WHERE id = %s", (r.member.id,))
                leases.fence(conn, r.attempt_id, "conversation_lost")
                conn.execute("UPDATE attempts SET result = %s WHERE id = %s", (Jsonb(result | {"ended_by": "conversation_lost"}), r.attempt_id))
            self._release_if_settled(conn, r.job_id, r.attempt_id, now)
            return False
        if res.cli.ok:
            sources.allow_model(conn, r.source, r.use.model)
        with conn.transaction():
            accepted = store.finish_session(conn, r.attempt_id, r.epoch, r.parent_digest, patch_digest,
                                            handoff_digest, result, now)
            if accepted and r.role == "reply" and res.cli.ok:
                talk.answer(conn, r.attempt_id, orchestrator.without_plan(res.cli.summary), now)
        if not accepted:
            log.info("job %s: session %s output is an orphan", r.job_id, r.attempt_id)
        self._release_if_settled(conn, r.job_id, r.attempt_id, now)
        return accepted

    @staticmethod
    def _keep_conversation(conn: psycopg.Connection, r: _Running, res: SessionResult) -> None:
        if res.kept and res.cli.session:
            team.keep(conn, r.member.id, res.cli.session, res.cli.total_by_model)
        elif not r.resumed:
            conn.execute("UPDATE agents SET session = '', spent = '{}' WHERE id = %s", (r.member.id,))

    def _record_shadow(self, conn: psycopg.Connection, r: _Running, res: SessionResult) -> None:
        """Owner-subscription usage from the CLI's own output: reporting only (§7.5, §9.7).
        Recorded even if the job already closed: shadow usage never touches the ledger, and it
        is what the owner's subscription really spent."""
        job = store.job_row(conn, r.job_id)
        for model, usage in sorted(res.cli.usage_by_model.items()):
            rate = metering.load_rate(conn, job["rate_card_version"], r.supplier, model)
            metering.record_shadow_usage(conn, r.attempt_id, f"cli:{model}", model, usage, rate)

    @staticmethod
    def _fail_attempt(conn: psycopg.Connection, attempt_id: UUID, reason: str, error: BaseException) -> None:
        with conn.transaction():
            leases.fence(conn, attempt_id, reason)
            conn.execute(
                "UPDATE attempts SET result = %s WHERE id = %s AND result IS NULL",
                (Jsonb({"ended_by": "error", "cli_ok": False, "error": repr(error)[:ERROR_CHARS]}), attempt_id))

    def _collect_sessions(self) -> bool:
        """Forget finished session threads (they recorded their own outcome). A thread that
        could not record (database error) leaves a lost attempt; a FaultInjected re-raises."""
        changed = False
        for aid, r in list(self._sessions.items()):
            if not r.future.done():
                continue
            del self._sessions[aid]
            exc = r.future.exception()
            if isinstance(exc, faults.FaultInjected):
                raise exc
            if exc is not None:
                log.error("job %s: recording session %s failed: %r", r.job_id, aid, exc)
                self._fail_attempt(self.conn, aid, "session_error", exc)
            changed = True
        return changed

    def _fence_untracked(self, job_id: UUID) -> bool:
        """A running explore attempt with no session thread here (e.g. a crash between dispatch and
        thread start, before recover() ran) can never finish: fence it. Safe only because this
        runner holds the database's runner lock (no other runner owns attempts)."""
        changed = False
        for a in store.running_attempts(self.conn, job_id):
            if a["kind"] == "explore" and a["id"] not in self._sessions:
                changed |= leases.fence(self.conn, a["id"], "untracked")
                self._remove_container(a["id"], a["kind"])
        return changed

    def _release_finished_holds(self, job_id: UUID) -> bool:
        now = self.clock()
        rows = self.conn.execute(
            """
            SELECT a.id FROM attempts a JOIN tasks t ON t.id = a.task_id
            WHERE a.job_id = %s AND t.kind = 'explore' AND a.state <> 'running'
            ORDER BY a.created_at, a.id
            """, (job_id,)).fetchall()
        released = False
        for a in rows:
            released |= self._release_if_settled(self.conn, job_id, a["id"], now)
        return released

    def _release_if_settled(self, conn: psycopg.Connection, job_id: UUID, attempt_id: UUID,
                            now: datetime) -> bool:
        if ledger.remaining(conn, job_id, attempt_id) <= 0:
            return False
        metering.settle_stale_reservations(conn, attempt_id, now, self.config.stale_after_s)
        if metering.unsettled_reservations(conn, attempt_id):
            return False
        return ledger.release_remaining(conn, job_id, attempt_id) > 0

    # ---- baseline and screen ----

    def _env(self, job_id: UUID, task: Task, tree: bytes | None = None, *, install: bool = True) -> environment.Env | None:
        """The environment of an open task's project, or of `tree` made from it; None if it needs nothing beside its files.
        For a thread that may wait: `install` False only takes what is there already."""
        if task.kind != "open":
            return None
        base = gate.build_candidate(grader_mod.repo_path(task), task.base_commit, b"", ("**",), ())
        with connect(self.config.database_url) as conn:
            chat = conn.execute("SELECT chat_id FROM chat_messages WHERE job_id = %s", (job_id,)).fetchone()
            chat_id = chat["chat_id"] if chat else None
            start = environment.start_of(conn, chat_id)
        recipe = environment.look(base.archive if tree is None else tree, environment.settings_of(base.archive), start)
        return None if recipe.empty else self.envs.prepare(recipe, task.image, chat_id, install=install)

    def _agents_env(self, job_id: UUID, task: Task, tree: bytes) -> environment.Env | None:
        """What is installed for the tree a session starts from, or else for the project as the round began."""
        env = self._env(job_id, task, tree, install=False)
        return env if env is None or env.volume else self._env(job_id, task, install=False) or env

    def _envs(self, job_id: UUID, task: Task, patch: bytes) -> dict[str, environment.Env]:
        """What Grader.grade gets of them."""
        base = self._env(job_id, task)
        made = gate.build_candidate(grader_mod.repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected) if task.kind == "open" else None
        env = self._env(job_id, task, made.archive) if made and made.ok else None
        if env is None and base is not None:
            env = environment.Env(environment.Recipe())         # the patch took all of it out
        return {k: e for k, e in (("env", env), ("base_env", base)) if e is not None}

    def _baseline(self, task: Task, job_id: UUID) -> BaselineRecord:
        """Baseline: build + visible tests on the base tree, timed.

        ok iff the base tree builds and the visible suite produces a usable test report with an
        executed count. The visible tests may FAIL on the base tree (for a bugfix task that is
        the bug); that is not a broken baseline. For perf tasks the screen bench must also run
        on the base tree: an empty-patch screen grade (base vs base) must not come back
        baseline_failed. check_seconds is the wall time of the build + visible-tests run.
        """
        if env := self._env(job_id, task):
            self._clean_environments()
        t0 = time.monotonic()
        b = self.grader.baseline(task, "screen", **({"env": env} if env else {}))
        check_seconds = time.monotonic() - t0
        detail: dict[str, Any] = {"reason": b.reason, "mode": "screen"}
        ok = b.ok and (b.visible is not None or task.kind == "open")
        if task.kind == "open":
            detail |= {"failed_ids": list(b.failed_ids), "failed_total": b.failed_total}
        if env:
            detail |= {"environment": env.facts(), "checks": list(b.checks), "app": b.app, "generated": list(b.generated)}
        if ok and task.kind == "perf":
            g = self.grader.grade(task, b"", "screen", baseline=b)
            perf = next((s.detail for s in g.stages if s.name == "perf"), None)
            detail["perf_verdict"] = g.verdict
            detail["perf"] = receipts.jsonable(perf) if perf is not None else None
            if g.verdict not in strategy.CANDIDATE_VERDICTS or perf is None:
                ok = False
                detail["reason"] = f"baseline bench did not run: {g.verdict}"
        return BaselineRecord(ok=ok, check_seconds=round(check_seconds, 3), visible_tests=b.visible,
                              detail=detail)

    def _clean_environments(self) -> None:
        try:
            self.envs.clean()
        except Exception:  # noqa: BLE001 - old volumes only take room
            log.warning("unused environments could not be removed", exc_info=True)

    def _unscreened(self, job_id: UUID) -> list[str]:
        """Patch digests of this job's accepted sessions with no screen evidence for this job."""
        rows = self.conn.execute(
            """
            SELECT a.output_digest, min(a.created_at) AS first FROM attempts a JOIN tasks t ON t.id = a.task_id
            WHERE a.job_id = %s AND t.kind = 'explore' AND a.state = 'succeeded' AND a.output_digest <> ''
              AND NOT EXISTS (SELECT 1 FROM evidence e
                              WHERE e.job_id = a.job_id AND e.artifact_digest = a.output_digest
                                AND e.stage = 'screen')
            GROUP BY a.output_digest ORDER BY first, a.output_digest
            """, (job_id,)).fetchall()
        return [r["output_digest"] for r in rows]

    # ---- grading ----

    def _frozen_digest(self, job_id: UUID) -> str | None:
        row = self.conn.execute(
            "SELECT parent_digest FROM tasks WHERE job_id = %s AND kind = 'grade' ORDER BY created_at, id LIMIT 1",
            (job_id,)).fetchone()
        return row["parent_digest"] if row else None

    def _grade_attempts(self, job_id: UUID) -> list[dict]:
        return self.conn.execute(
            "SELECT a.id, a.state, a.result FROM attempts a JOIN tasks t ON t.id = a.task_id "
            "WHERE a.job_id = %s AND t.kind = 'grade' ORDER BY a.created_at, a.id", (job_id,)).fetchall()

    def _step_grading(self, job: dict, task: Task) -> bool:
        job_id = job["id"]
        if job["cancel_requested_at"] is not None:
            return store.set_state(self.conn, job_id, "grading", "settling", reason=R_CANCELLED)
        frozen = self._frozen_digest(job_id)
        key = ("grade", job_id)
        if key in self._checks:
            c = self._done_check(key)
            if c is None:
                return False   # the grade worker is still running (and renewing its lease)
            return self._apply_grade(job, c, frozen)
        attempts = self._grade_attempts(job_id)
        running = [a for a in attempts if a["state"] == "running"]
        if running:   # no grade worker here, so it is from a crashed run
            for a in running:
                leases.fence(self.conn, a["id"], "grade_lost")
            return True
        if frozen is None or any(a["state"] == "succeeded" for a in attempts):
            return store.set_state(self.conn, job_id, "grading", "settling")   # defensive
        now = self.clock()
        if now >= job["deadline"]:
            return store.set_state(self.conn, job_id, "grading", "settling", reason=R_DEADLINE)
        lost = [a for a in attempts if a["state"] == "lost"]
        if lost:
            if len(attempts) >= MAX_GRADE_ATTEMPTS:
                return store.set_state(self.conn, job_id, "grading", "settling", reason=R_GRADER_UNAVAILABLE)
            for a in lost:
                ledger.release_remaining(self.conn, job_id, a["id"])
            try:
                ledger.rehold_reserve(self.conn, job_id, len(attempts) + 1)
            except ledger.ReserveRefused as e:
                log.warning("job %s: cannot re-hold the grading reserve (%s)", job_id, e)
                return store.set_state(self.conn, job_id, "grading", "settling", reason=R_GRADER_UNAVAILABLE)
            faults.point("rehold")
        if self._in_flight() >= self._check_workers():
            return False   # no free check worker: dispatch later (the deadline check above still applies)
        task_id = store.open_grade_task(self.conn, job_id, frozen)
        try:
            d = scheduler.dispatch(self.conn, task_id, "grader", 0, now, lease_s=GRADE_LEASE_S)
        except scheduler.DispatchRefused as e:
            reason = R_DEADLINE if e.reason == "deadline_passed" else R_GRADER_UNAVAILABLE
            log.warning("job %s: grade dispatch refused (%s)", job_id, e.reason)
            return store.set_state(self.conn, job_id, "grading", "settling", reason=reason)
        patch = self.objects.get(frozen)
        self._submit_check(key, lambda: self._grade_worker(task, patch, d.attempt_id, job_id),
                           digest=frozen, attempt_id=d.attempt_id, epoch=d.epoch)
        return True

    def _grade_worker(self, task: Task, patch: bytes, attempt_id: UUID, job_id: UUID) -> tuple[GradeResult, float]:
        """Run the final grade; renew the grade attempt's lease meanwhile."""
        stop = threading.Event()
        renewer = threading.Thread(target=self._renew_grade_lease, args=(attempt_id, stop),
                                   name=f"swarm-grade-renew-{attempt_id.hex[:8]}", daemon=True)
        renewer.start()
        try:
            t0 = time.monotonic()
            g = self.grader.grade(task, patch, "final", **self._envs(job_id, task, patch))
            return g, time.monotonic() - t0
        finally:
            stop.set()

    def _renew_grade_lease(self, attempt_id: UUID, stop: threading.Event) -> None:
        conn = None
        try:
            while not stop.wait(GRADE_RENEW_S):
                if self._closed.is_set():
                    return
                conn = conn or connect(self.config.database_url)
                now = self.clock()
                if not leases.renew(conn, attempt_id, now, GRADE_LEASE_S):
                    log.warning("grade attempt %s lost its lease", attempt_id)
                    return
                leases.record_progress(conn, attempt_id, now)
        except Exception:  # noqa: BLE001 - the lease then expires and the sweep fences it
            log.exception("grade attempt %s: lease renewal failed", attempt_id)
        finally:
            if conn is not None:
                conn.close()

    def _apply_grade(self, job: dict, c: _Check, frozen: str | None) -> bool:
        job_id = job["id"]
        out, exc = self._result(c)
        if exc is not None:   # a lost grade attempt; the next step re-holds
            log.error("job %s: final grade failed: %r", job_id, exc)
            self._fail_attempt(self.conn, c.attempt_id, "grader_error", exc)
            return True
        g, seconds = out
        faults.point("grade")
        rate = float((job["settings"] or {}).get("grade_micros_per_second", 0) or 0)
        cost = int(round(rate * seconds))
        done = self.clock()
        with self.conn.transaction():
            # lock order: job row first, then the ledger account (charge), then the attempt chain
            cancelled = self.conn.execute(
                "SELECT cancel_requested_at IS NOT NULL AS c FROM jobs WHERE id = %s FOR NO KEY UPDATE",
                (job_id,)).fetchone()["c"]
            if cost > 0:
                ledger.charge(self.conn, job_id, c.attempt_id, cost, "grade")
            if cancelled:   # cancel arrived while grading: the grade does not count (§9.5)
                leases.fence(self.conn, c.attempt_id, "cancelled")
                store.set_state(self.conn, job_id, "grading", "settling", reason=R_CANCELLED)
                return True
            result = {"grade": grade_to_json(g), "seconds": round(seconds, 3), "cost_micros": cost}
            if store.finish_session(self.conn, c.attempt_id, c.epoch, frozen, frozen, None, result, done):
                store.record_evidence(self.conn, job_id, frozen, "final", g.verdict, public_metrics(g),
                                      g.evaluator_version)
                store.set_state(self.conn, job_id, "grading", "settling", reason=g.verdict)
        return True

    # ---- settling ----

    def _step_settling(self, job: dict, task: Task | None) -> bool:
        job_id = job["id"]
        self._drop_done_checks(job_id)
        changed = False
        for a in store.running_attempts(self.conn, job_id):
            changed |= leases.fence(self.conn, a["id"], "settle")
            self._let_go(a["id"], a["kind"])
        talk.close(self.conn, job_id)
        now = self.clock()
        if not settlement.reconcile(self.conn, job_id, now, self.config.stale_after_s).done:
            return changed
        settlement.release_all(self.conn, job_id)
        faults.point("settle")

        job = store.job_row(self.conn, job_id)
        outcome, reason = self._outcome(job)
        frozen = self._frozen_digest(job_id)
        grade = self._stored_grade(job_id)
        image = self._image_id(task) if task is not None else None
        b = bill.itemise(self.conn, job_id)
        payload = receipts.build_payload(
            job=job, task=task, image_digest=image, candidate_digest=frozen,
            evaluator_version=(grade.evaluator_version if grade is not None
                               else grader_mod.evaluator_version(task, image) if task is not None else None),
            grade=grade, bill=b, outcome=outcome, reason=reason, timestamps=self._timestamps(job))
        self._check_consistent(payload, outcome, grade)
        signed = receipts.sign(self.key, payload)
        receipts.write_bundle(self.results_dir(job_id), signed,
                              self.objects.get(frozen) if frozen else None, b,
                              receipts.timing_from_grade(grade), task)
        faults.point("sign")
        settlement.close(self.conn, job_id, outcome, reason, signed, candidate_digest=frozen)
        faults.point("notify")
        return True

    @staticmethod
    def _check_consistent(payload: dict, outcome: str, grade: GradeResult | None) -> None:
        """Never sign a receipt whose verdict disagrees with its outcome: raise (the step logs
        it and the job stays settling) rather than publish a dishonest receipt."""
        verdict = payload["verdict"]
        if grade is not None:
            ok = verdict == grade.verdict and final_outcome(verdict) == outcome == payload["outcome"]
        else:
            ok = verdict is None and outcome not in ("accepted", "rejected") and payload["outcome"] == outcome
        if not ok:
            raise RuntimeError(f"inconsistent receipt: outcome {outcome!r}, verdict {verdict!r}, "
                               f"grade {grade.verdict if grade is not None else None!r}")

    def results_dir(self, job_id: UUID) -> Path:
        return Path(self.config.home) / "results" / str(job_id)

    def _final_evidence(self, job_id: UUID, digest: str | None) -> dict | None:
        if digest is None:
            return None
        return self.conn.execute(
            "SELECT verdict, created_at FROM evidence WHERE job_id = %s AND artifact_digest = %s "
            "AND stage = 'final' ORDER BY id LIMIT 1", (job_id, digest)).fetchone()

    def _has_screened_candidate(self, job_id: UUID) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM evidence WHERE job_id = %s AND stage = 'screen' AND verdict = ANY(%s) LIMIT 1",
            (job_id, sorted(strategy.CANDIDATE_VERDICTS))).fetchone() is not None

    def _outcome(self, job: dict) -> tuple[str, str | None]:
        """The job's outcome, derived only from stored state (see the module docstring)."""
        job_id = job["id"]
        grade = self._stored_grade(job_id)
        if grade is not None:   # graded: nothing else can have moved the job on (one transaction)
            return final_outcome(grade.verdict), grade.verdict
        reason = job["outcome_reason"]
        if reason == R_DEADLINE:
            if self._frozen_digest(job_id) is not None or self._has_screened_candidate(job_id):
                return "inconclusive", reason
            return "no_candidate", reason
        fixed = {R_CANCELLED: "cancelled", R_BASELINE: "baseline_failed", R_BASELINE_ERROR: "baseline_failed",
                 R_GRADER_UNAVAILABLE: "inconclusive", R_TASK_UNAVAILABLE: "inconclusive",
                 R_TASK_CHANGED: "inconclusive", R_NO_CANDIDATE: "no_candidate"}
        if reason in fixed:
            return fixed[reason], reason
        if job["cancel_requested_at"] is not None:
            return "cancelled", R_CANCELLED
        rec = store.baseline(self.conn, job_id)
        if rec is not None and not rec.ok:
            return "baseline_failed", R_BASELINE
        return "no_candidate", reason or R_NO_CANDIDATE

    def _stored_grade(self, job_id: UUID) -> GradeResult | None:
        """THIS job's accepted final grade (a succeeded grade attempt's result), if any."""
        for a in reversed(self._grade_attempts(job_id)):
            if a["state"] == "succeeded" and (a["result"] or {}).get("grade"):
                return grade_from_json(a["result"]["grade"])
        return None

    def _timestamps(self, job: dict) -> dict[str, Any]:
        base = self.conn.execute("SELECT created_at FROM job_baselines WHERE job_id = %s",
                                 (job["id"],)).fetchone()
        final = self._final_evidence(job["id"], self._frozen_digest(job["id"]))
        return {"created_at": job["created_at"], "deadline": job["deadline"],
                "cancel_requested_at": job["cancel_requested_at"],
                "baseline_at": base["created_at"] if base else None,
                "graded_at": final["created_at"] if final else None}

    # ---- helpers ----

    def _image_id(self, task: Task) -> str:
        fn = getattr(self.grader, "image_id", None) or self.grader.sandbox.image_id
        return fn(task.image)

    def _remove_container(self, attempt_id: UUID, kind: str) -> None:
        if kind != "explore":
            return   # grade containers are owned by the grader (removed in its finally blocks)
        try:
            self.sandbox.destroy(agent_container(attempt_id))
        except Exception:  # noqa: BLE001 - best effort (§9.1); swarmd's startup sweep catches leftovers
            log.warning("could not remove container for attempt %s", attempt_id, exc_info=True)


__all__ = ["Runner", "RunnerConfig", "grade_from_json", "grade_to_json", "final_outcome", "agent_container"]
