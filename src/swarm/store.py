"""Runner-facing database helpers. Each function is one short transaction.

Lock order everywhere: jobs -> tasks -> attempts, with FOR NO KEY UPDATE (see ledger.py).
Called inside a caller's transaction, a function's transaction becomes a savepoint, so callers
can group several of them atomically (e.g. set_state + open_grade_task at Freeze).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import attached, chats, crew, findings, jobs, leases, ledger, names, orchestrator, outbox, proof, requirements, sources, talk, team, vitals
from swarm.tasks import Task
from swarm.views import AgentView, BaselineRecord, JobView, QuestionView, RoundView, RunningSession, SessionRecord, SwarmView

# Job state machine below `closed`; closing is settlement.close's job (it sets the outcome).
TRANSITIONS = {("open", "grading"), ("open", "settling"), ("grading", "settling")}
FINISHED_ATTEMPT_STATES = ("succeeded", "failed", "lost")

request_cancel = jobs.request_cancel


class Objects(Protocol):
    def get(self, digest: str) -> bytes: ...


# ---- jobs ----

def active_jobs(conn: psycopg.Connection) -> list[UUID]:
    """Every job not yet closed, oldest first."""
    rows = conn.execute("SELECT id FROM jobs WHERE state <> 'closed' ORDER BY created_at, id").fetchall()
    return [r["id"] for r in rows]


def job_row(conn: psycopg.Connection, job_id: UUID) -> dict:
    row = jobs.get_job(conn, job_id)
    if row is None:
        raise LookupError(f"unknown job {job_id}")
    return row


def set_state(conn: psycopg.Connection, job_id: UUID, from_state: str, to_state: str,
              reason: str | None = None) -> bool:
    """Compare-and-set the job state: open -> grading | settling, grading -> settling.

    Returns False if the job is not in `from_state` (someone else moved it). `reason`, if given,
    is stored in jobs.outcome_reason (e.g. grader_unavailable). Emits `job.state`.
    Raises ValueError for any other transition; `closed` is reached only via settlement.close.
    """
    if (from_state, to_state) not in TRANSITIONS:
        raise ValueError(f"illegal job transition {from_state} -> {to_state}")
    with conn.transaction():
        cur = conn.execute(
            "UPDATE jobs SET state = %s, outcome_reason = COALESCE(%s, outcome_reason) "
            "WHERE id = %s AND state = %s",
            (to_state, reason, job_id, from_state),
        )
        if cur.rowcount != 1:
            return False
        outbox.emit(conn, "job.state", {"job_id": str(job_id), "from": from_state, "to": to_state,
                                        "reason": reason})
        return True


# ---- baseline ----

def record_baseline(conn: psycopg.Connection, job_id: UUID, rec: BaselineRecord) -> None:
    """Store the job's baseline (first record wins) and mark its baseline task done."""
    with conn.transaction():
        conn.execute("SELECT 1 FROM jobs WHERE id = %s FOR NO KEY UPDATE", (job_id,))
        conn.execute(
            "INSERT INTO job_baselines (job_id, ok, check_seconds, visible_tests, detail) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (job_id) DO NOTHING",
            (job_id, rec.ok, rec.check_seconds, rec.visible_tests, Jsonb(dict(rec.detail))),
        )
        cur = conn.execute(
            "UPDATE tasks SET state = 'done' WHERE job_id = %s AND kind = 'baseline' AND state <> 'done'",
            (job_id,),
        )
        if cur.rowcount:
            outbox.emit(conn, "job.baseline", {"job_id": str(job_id), "ok": rec.ok})


def renew_baseline(conn: psycopg.Connection, job_id: UUID, rec: BaselineRecord) -> None:
    """Replace it: the packages it was made with are not those that the judge has now."""
    conn.execute("UPDATE job_baselines SET ok = %s, check_seconds = %s, visible_tests = %s, detail = %s WHERE job_id = %s",
                 (rec.ok, rec.check_seconds, rec.visible_tests, Jsonb(dict(rec.detail)), job_id))


def baseline(conn: psycopg.Connection, job_id: UUID) -> BaselineRecord | None:
    row = conn.execute("SELECT * FROM job_baselines WHERE job_id = %s", (job_id,)).fetchone()
    return _baseline(row)


def _baseline(row: dict | None) -> BaselineRecord | None:
    if row is None:
        return None
    return BaselineRecord(ok=row["ok"], check_seconds=float(row["check_seconds"]),
                          visible_tests=row["visible_tests"], detail=row["detail"] or {})


# ---- artifacts and evidence ----

def put_artifact(conn: psycopg.Connection, job_id: UUID, digest: str, kind: str,
                 parent_digests: list[str], attempt_id: UUID | None, label: str = "public") -> None:
    """Record that `job_id` (attempt `attempt_id`) produced the object `digest`. Idempotent.

    Objects are global and content-addressed: `artifacts` keeps one row per digest (its first
    producer, kept for backward compatibility); `job_artifacts` attributes the digest to each job
    that produced it, so two jobs with the same patch never share attribution or evidence. Within
    a job the link names an accepted (succeeded) producer once there is one: a later producer of
    the same digest replaces a lost/orphaned one (e.g. a retry after a crash between the artifact
    write and finish_session), never a succeeded one."""
    with conn.transaction():
        conn.execute(
            "INSERT INTO artifacts (digest, job_id, kind, parent_digests, producing_attempt_id, label) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (digest) DO NOTHING",
            (digest, job_id, kind, list(parent_digests), attempt_id, label),
        )
        conn.execute(
            "INSERT INTO job_artifacts (job_id, digest, kind, parent_digests, producing_attempt_id) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (job_id, digest, kind) DO UPDATE "
            "SET producing_attempt_id = EXCLUDED.producing_attempt_id, parent_digests = EXCLUDED.parent_digests "
            "WHERE job_artifacts.producing_attempt_id IS DISTINCT FROM EXCLUDED.producing_attempt_id "
            "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.id = job_artifacts.producing_attempt_id "
            "AND a.state = 'succeeded')",
            (job_id, digest, kind, list(parent_digests), attempt_id),
        )


def record_evidence(conn: psycopg.Connection, job_id: UUID, artifact_digest: str, stage: str, verdict: str,
                    metrics: dict[str, Any], evaluator_version: str) -> None:
    """Append grader evidence for `job_id`'s artifact (failures kept on purpose). Evidence is
    per job: every read filters by job_id. build_view uses the job's latest screen row."""
    conn.execute(
        "INSERT INTO evidence (job_id, artifact_digest, stage, verdict, metrics, evaluator_version) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (job_id, artifact_digest, stage, verdict, Jsonb(dict(metrics)), evaluator_version),
    )


# ---- grade task ----

def open_grade_task(conn: psycopg.Connection, job_id: UUID, frozen_digest: str) -> UUID:
    """The job's live grade task for `frozen_digest`, creating it if there is none.

    Idempotent: a ready or leased grade task for the digest is returned as is, so a runner
    restarted after Freeze does not open a second one. After a lost grade attempt (its task is
    `interrupted`) a new task is created. Requires the job to be `grading` (ValueError).
    """
    with conn.transaction():
        job = conn.execute("SELECT state FROM jobs WHERE id = %s FOR NO KEY UPDATE", (job_id,)).fetchone()
        if job is None or job["state"] != "grading":
            raise ValueError(f"job {job_id} is not grading")
        live = conn.execute(
            "SELECT id FROM tasks WHERE job_id = %s AND kind = 'grade' AND parent_digest = %s "
            "AND state IN ('ready', 'leased') ORDER BY created_at DESC LIMIT 1",
            (job_id, frozen_digest),
        ).fetchone()
        if live is not None:
            return live["id"]
        return jobs.add_task(conn, job_id, "grade", parent_digest=frozen_digest)


# ---- attempts ----

def running_attempts(conn: psycopg.Connection, job_id: UUID | None = None) -> list[dict]:
    """Running attempts (any kind), oldest first: id, task_id, job_id, epoch, kind, supplier,
    hold_micros, lease_expires_at, last_progress_at, created_at."""
    return conn.execute(
        """
        SELECT a.id, a.task_id, a.job_id, a.epoch, t.kind, a.supplier, a.hold_micros,
               a.lease_expires_at, a.last_progress_at, a.created_at
        FROM attempts a JOIN tasks t ON t.id = a.task_id
        WHERE a.state = 'running' AND (%(job)s::uuid IS NULL OR a.job_id = %(job)s::uuid)
        ORDER BY a.created_at, a.id
        """,
        {"job": job_id},
    ).fetchall()


def finish_session(conn: psycopg.Connection, attempt_id: UUID, epoch: int, expected_parent: str | None,
                   patch_digest: str | None, handoff_digest: str | None, result: dict[str, Any],
                   now: datetime) -> bool:
    """Accept a session's output (leases.complete CAS) and store its summary, atomically.

    output_digest is the patch digest, or "" when the session produced no patch; the attempt is
    marked succeeded either way. attempts.result = result + {"patch_digest", "handoff_digest"}.
    Returns False for an orphan (CAS failed: fenced, expired, wrong parent, job no longer in the
    state the task needs): the result is still stored (with "orphan": true) if the attempt
    exists, and a still-running attempt is fenced ("orphan") so it stops counting as running.
    """
    summary = {**result, "patch_digest": patch_digest, "handoff_digest": handoff_digest}
    with conn.transaction():
        ok = leases.complete(conn, attempt_id, epoch, patch_digest or "", expected_parent, now)
        if not ok:
            summary["orphan"] = True
            leases.fence(conn, attempt_id, "orphan")  # False (no-op) unless still running
        cur = conn.execute("UPDATE attempts SET result = %s WHERE id = %s", (Jsonb(summary), attempt_id))
        if cur.rowcount == 0:
            return False
        return ok


# ---- the strategy's view ----

def build_view(conn: psycopg.Connection, job_id: UUID, task: Task, now: datetime,
               objects: Objects | None = None) -> JobView:
    """Assemble views.JobView from one consistent snapshot of the database.

    `objects` (an ObjectStore) is used to read each session's HANDOFF.md text; without it
    handoffs are "". max_sessions / session_timeout_s come from jobs.settings, else the task's
    [defaults].
    """
    outermost = conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with conn.transaction():
        if outermost:  # one snapshot for every read below (must be the first statement)
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        job = job_row(conn, job_id)
        settings = job["settings"] or {}
        sessions = tuple(_session(conn, job_id, a, objects) for a in conn.execute(
            """
            SELECT a.id, a.state, a.output_digest, a.result, t.parent_digest, t.role, t.lane, t.wave, t.source, t.agent_id
            FROM attempts a JOIN tasks t ON t.id = a.task_id
            WHERE a.job_id = %s AND t.kind IN ('explore', 'merge') AND a.state = ANY(%s)
            ORDER BY a.created_at, a.id
            """,
            (job_id, list(FINISHED_ATTEMPT_STATES)),
        ).fetchall())
        running = conn.execute(
            "SELECT t.role, t.lane, t.wave, t.parent_digest, a.created_at, t.agent_id, a.id, t.source FROM attempts a JOIN tasks t ON t.id = a.task_id "
            "WHERE a.job_id = %s AND t.kind IN ('explore', 'merge') AND a.state = 'running' ORDER BY a.created_at, a.id",
            (job_id,),
        ).fetchall()
        return JobView(
            job_id=job_id,
            kind=task.kind,
            prompt=task.prompt,
            perf_pairs=task.perf.pairs if task.perf is not None else 0,
            cap_micros=int(job["cap_micros"]),
            grading_reserve_micros=int(job["grading_reserve_micros"]),
            committed_micros=ledger.committed(conn, job_id),
            deadline=job["deadline"],
            now=now,
            max_sessions=int(settings.get("max_sessions", task.defaults.max_sessions)),
            session_timeout_s=int(settings.get("session_timeout_s", task.defaults.session_timeout_s)),
            baseline=baseline(conn, job_id),
            sessions=sessions,
            running_attempts=sum(r["role"] != "merge" for r in running),       # that one is no session
            cancel_requested=job["cancel_requested_at"] is not None,
            strategy=job["strategy"],
            running=tuple(RunningSession(r["role"], r["lane"], r["wave"], r["parent_digest"], r["created_at"], r["agent_id"], r["id"], r["source"]) for r in running),
            swarm=swarm_view(conn, job_id, job, now, objects),
            asked=_asked(conn, job_id),
            proof=proof.view(conn, job_id, objects),
        )


ROUNDS_KNOWN = 12
TURNS_KNOWN, TASKS_KNOWN, FILES_KNOWN = 8, 3, 30       # of each agent
REPAIRS = ("repair it", orchestrator.SETTLE)        # how the brief of a turn begins that only repairs what was made before


def swarm_view(conn: psycopg.Connection, job_id: UUID, job: dict | None = None, at: datetime | None = None,
               objects: Objects | None = None) -> SwarmView | None:
    """What a round's agents are told about the project's swarm; None for a job that is not a round."""
    now = conn.execute("SELECT m.*, c.fresh_from, c.picks FROM chat_messages m JOIN chats c ON c.id = m.chat_id WHERE m.job_id = %s", (job_id,)).fetchone()
    if now is None:
        return None
    members = team.of_chat(conn, now["chat_id"], retired=True)
    called, seen = {m.id: m.name for m in members}, [m for m in members if not m.retired]
    job = job or job_row(conn, job_id)
    mine_are = sources.job_sources(job)
    on = {s.name: crew.kind_of(s) for s in mine_are}
    did = _did(conn, [m.id for m in seen if m.kind == team.WORKER], now["position"], objects)
    mates, wishes = crew.mates((now["known"] or {}).get("crew")), (now["known"] or {}).get("preferences") or {}
    known = {m.id: AgentView(m.id, m.name, m.cli, bool(m.session), on.get(m.source, ""), area=m.area, **did.get(m.id, {})) for m in seen}
    known = {i: a if a.goes_on else replace(a, full=None) for i, a in known.items()}
    # those that came in this round are not there to choose from: the plan would mean somebody else once they are. A crew is there from the start
    mine = {r["agent_id"] for r in conn.execute("SELECT agent_id FROM tasks WHERE job_id = %s AND agent_id IS NOT NULL", (job_id,)).fetchall()}
    old = {r["agent_id"] for r in conn.execute("SELECT DISTINCT agent_id FROM tasks WHERE agent_id = ANY(%s) AND job_id <> %s",
                                               (list(mine), job_id)).fetchall()}
    rounds = []
    before = now["known"] or {}
    for r in chats.rounds(conn, now["chat_id"], now["fresh_from"], before.get("folder")):
        if r["position"] >= now["position"]:
            break
        work = conn.execute(
            "SELECT t.agent_id, a.result->>'summary' AS said, t.role FROM attempts a JOIN tasks t ON t.id = a.task_id "
            "WHERE a.job_id = %s AND t.kind = 'explore' AND t.role <> 'reply' AND t.agent_id IS NOT NULL ORDER BY a.created_at, a.id", (r["job_id"],)).fetchall()
        # a plan that had to go back was told to nobody
        last = next((w for w in reversed(work) if w["role"] == "route"), None)
        asked = orchestrator.asked(r["outcome_reason"], [(w["role"], w["said"] or "") for w in work])
        left = chats.documents_left(conn, r["job_id"]) if asked else None
        rounds.append(RoundView(r["text"], called.get(r["to_agent"], ""),
                                tuple((called[w["agent_id"]], orchestrator.without_plan(w["said"] or "")) for w in work if w["role"] != "route" or w is last),
                                _told(conn, r["job_id"], called), r["ended"] if left or not asked else "It ended with these questions to the person.", asked,
                                bool(asked) and orchestrator.designs(work[-1]["said"] or ""), str(r["job_id"]), r["ended"].startswith(chats.TAKEN_OUT), frozenset(j for j, there in ((r["known"] or {}).get("folder") or {}).items() if not there)))
    facts = now["facts"]
    return SwarmView(attached.noted(now["text"], now["files"], now["position"]), known.get(now["to_agent"]), next((known[m.id] for m in seen if m.kind == team.ORCHESTRATOR), None),
                     tuple(known[m.id] for m in seen if m.kind == team.WORKER and (mates or m.id not in mine - old)), tuple(rounds[-ROUNDS_KNOWN:]),
                     tuple(facts.get("changed", ())[:chats.CHANGED_SHOWN]), bool(facts.get("set_aside")), _told(conn, job_id, called),
                     sources.kinds(conn, mine_are, job["rate_card_version"], at or datetime.now(timezone.utc), job["tenant"]), now["picks"],
                     first_new=max((m.nth + 1 for m in members if m.kind == team.WORKER and m.id not in mine - old), default=0),
                     owners=tuple((who and UUID(who), why, fresh) for who, why, fresh in job["plan"]["owners"]) if job["plan"] else None,
                     unproven=tuple(map(tuple, before["open"])) if "open" in before else requirements.open_of(conn, now["chat_id"], now["position"]),
                     findings=findings.before(conn, now["chat_id"], now["position"]), crew=mates,
                     wishes=wishes.get("project", ""), wishes_all=wishes.get("all", ""), wishes_gone=not wishes and conn.execute(
                         "SELECT 1 FROM chat_messages WHERE chat_id = %s AND position > %s AND position < %s AND known ? 'preferences' LIMIT 1",
                         (now["chat_id"], now["fresh_from"], now["position"])).fetchone() is not None)


def _did(conn: psycopg.Connection, agents: list[UUID], before: int, objects: Objects | None) -> dict[UUID, dict[str, Any]]:
    """What each agent did in the rounds before this one: the fields of AgentView from `tasks` on."""
    turns: dict[UUID, list[dict]] = {}
    for r in conn.execute(
            """
            SELECT g.id, w.* FROM unnest(%(agents)s::uuid[]) AS g(id) CROSS JOIN LATERAL (
                SELECT a.id AS attempt_id, a.created_at, t.told->>'brief' AS brief, a.result->>'handoff_digest' AS notes,
                       COALESCE(t.told->>'task', CASE WHEN m.to_agent = g.id THEN m.text END, t.told->>'brief', '') AS task,
                       left(a.result->>'summary', 4000) AS said, v.facts,
                       CASE WHEN a.state = 'succeeded' AND a.output_digest IS DISTINCT FROM t.parent_digest THEN ARRAY(
                           SELECT p.path #>> '{}' FROM
                               (SELECT e.metrics FROM evidence e WHERE e.job_id = a.job_id AND e.artifact_digest = a.output_digest AND e.stage = 'screen'
                                ORDER BY e.id DESC LIMIT 1) e, jsonb_path_query(e.metrics, '$.gate.changes[*].path') WITH ORDINALITY p(path, n)
                           -- a patch has what it started from in it, too, and that was somebody else's
                           WHERE NOT starts_with(p.path #>> '{}', 'docs/superpowers/') AND p.path <> ALL (ARRAY(
                               SELECT jsonb_path_query(b.metrics, '$.gate.changes[*].path') FROM evidence b WHERE b.job_id = a.job_id AND b.stage = 'screen'
                                   AND (b.artifact_digest = t.parent_digest OR t.told->'joins' ? b.artifact_digest)))
                           ORDER BY p.n LIMIT %(files)s) END AS files
                FROM tasks t JOIN attempts a ON a.task_id = t.id JOIN chat_messages m ON m.job_id = a.job_id
                LEFT JOIN vitals v ON v.attempt_id = a.id
                WHERE t.agent_id = g.id AND t.role = 'work' AND m.position < %(before)s
                ORDER BY a.created_at DESC, a.id DESC LIMIT %(n)s) w
            ORDER BY w.created_at DESC, w.attempt_id DESC
            """, {"agents": agents, "before": before, "n": TURNS_KNOWN, "files": FILES_KNOWN}).fetchall():
        turns.setdefault(r["id"], []).append(r)
    out = {}
    for i, mine in turns.items():        # the newest first
        tasks = [t for t in mine if not (t["brief"] or "").startswith(REPAIRS)] or mine
        briefs = list(dict.fromkeys(t["brief"] for t in tasks if t["brief"]))[:TASKS_KNOWN]
        out[i] = {"tasks": tuple(reversed(briefs)), "task": tasks[0]["task"], "said": next((t["said"] for t in mine if (t["said"] or "").strip()), ""),
                  "files": tuple(dict.fromkeys(f for t in mine for f in t["files"] or ()))[:FILES_KNOWN],
                  "notes": _text(objects, next((t["notes"] for t in mine if t["notes"]), None)),
                  "full": next((p for t in mine if (p := vitals.full(t["facts"] or {})) is not None), None)}
    return out


def _told(conn: psycopg.Connection, job_id: UUID, called: dict[UUID, str]) -> tuple[tuple[str, str], ...]:
    rows = conn.execute("SELECT t.agent_id, m.text, m.files, m.position FROM chat_messages m JOIN attempts a ON a.id = m.attempt_id JOIN tasks t ON t.id = a.task_id "
                        "WHERE a.job_id = %s AND m.told_at IS NOT NULL ORDER BY m.position", (job_id,)).fetchall()
    return tuple((called.get(r["agent_id"], ""), attached.noted(r["text"], r["files"], r["position"])) for r in rows)


def _asked(conn: psycopg.Connection, job_id: UUID) -> tuple[QuestionView, ...]:
    out = []
    for q in talk.waiting(conn, job_id):
        m = team.get(conn, q["to_agent"])
        out.append(QuestionView(q["id"], q["from_attempt"], names.called(q["from_kind"], q["from_nth"], q["from_name"]),
                                AgentView(m.id, m.name, m.cli, bool(m.session)), q["text"], q["tries"]))
    return tuple(out)


def _session(conn: psycopg.Connection, job_id: UUID, a: dict, objects: Objects | None) -> SessionRecord:
    result = a["result"] or {}
    lost = a["state"] == "lost"
    # Only an accepted (CAS-succeeded) output counts; an orphan's patch never does.
    patch = (a["output_digest"] or None) if a["state"] == "succeeded" else None
    handoff_digest = result.get("handoff_digest") or _linked(conn, a["id"], "handoff")
    screen = None
    if patch is not None:
        screen = conn.execute(
            "SELECT verdict, metrics FROM evidence WHERE job_id = %s AND artifact_digest = %s "
            "AND stage = 'screen' ORDER BY id DESC LIMIT 1",
            (job_id, patch),
        ).fetchone()
    cost = conn.execute(
        "SELECT COALESCE(SUM(amount_micros), 0) AS c FROM ledger "
        "WHERE job_id = %s AND attempt_id = %s AND entry_type = 'charge'",
        (job_id, a["id"]),
    ).fetchone()["c"]
    return SessionRecord(
        attempt_id=a["id"],
        parent_digest=a["parent_digest"],
        patch_digest=patch,
        handoff=_text(objects, handoff_digest),
        ended_by=result.get("ended_by") or ("lease_lost" if lost else "error"),
        cli_ok=bool(result.get("cli_ok", False)),
        cost_micros=int(cost),
        screen_verdict=screen["verdict"] if screen else None,
        screen_metrics=(screen["metrics"] or {}) if screen else {},
        lost=lost,
        role=a["role"],
        lane=a["lane"],
        wave=a["wave"],
        source=a["source"],
        duration_s=float(result.get("duration_s") or 0),
        said=result.get("summary") or "",
        agent=a["agent_id"],
        conflicts=tuple(result.get("conflicts") or ()),
        rebuild=result.get("rebuild") or "",
        proof_digest=result.get("proof_digest") if a["state"] == "succeeded" else None,
        documents=result.get("documents") if a["state"] == "succeeded" else None,
    )


def _linked(conn: psycopg.Connection, attempt_id: UUID, kind: str) -> str | None:
    row = conn.execute(
        "SELECT digest FROM job_artifacts WHERE producing_attempt_id = %s AND kind = %s "
        "ORDER BY created_at DESC LIMIT 1",
        (attempt_id, kind),
    ).fetchone()
    return row["digest"] if row else None


def _text(objects: Objects | None, digest: str | None) -> str:
    if objects is None or not digest:
        return ""
    try:
        return objects.get(digest).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a missing/corrupt handoff must not stop the job
        return ""
