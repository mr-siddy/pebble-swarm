"""Read-only views for the web UI: every job in brief, and one job in full.

`job_detail` is everything the UI draws one swarm from: its sessions (attempts), the patches they
made with their screen verdicts, each session's model calls, and the job's event history (the
outbox rows, which carry the time of every state change). One consistent snapshot per call.

Hidden-test data never leaves here: of a final grade only the verdict and the pass/fail of each
public stage are returned, never `attempts.result` as a whole (a grade's holds private_detail).
"""
from __future__ import annotations

import io
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from swarm import activity, bill, gate, names, vitals
from swarm.grader import repo_path
from swarm.objects import CorruptObject, MissingObject, ObjectStore
from swarm.tasks import Task

LIST_LIMIT = 200
WORLD_LIMIT = 500
NOTES_CHARS = 8_000
GOAL_CHARS = 1_200
SCREEN_STAGE_KEYS = ("reason", "expected", "executed", "failures", "errors", "skipped", "outcome", "tested",
                     "median_ratio", "ci_low", "ci_high", "mem_ratio", "pairs", "error")


def job_name(task_path: str | None) -> str:
    return Path(task_path).name if task_path else "job"


def list_jobs(conn: psycopg.Connection, tenant: str, limit: int = LIST_LIMIT) -> list[dict]:
    """The tenant's jobs, newest first."""
    rows = conn.execute(
        """
        SELECT j.id, j.task_path, j.state, j.outcome, j.outcome_reason, j.strategy, j.agent, j.created_at,
               j.deadline, j.cap_micros, j.cancel_requested_at,
               COALESCE((SELECT sum(amount_micros) FROM ledger l
                         WHERE l.job_id = j.id AND l.entry_type = 'charge'), 0) AS spent,
               (SELECT count(*) FROM attempts a JOIN tasks t ON t.id = a.task_id
                WHERE a.job_id = j.id AND t.kind = 'explore') AS sessions,
               (SELECT count(*) FROM attempts a JOIN tasks t ON t.id = a.task_id
                WHERE a.job_id = j.id AND t.kind = 'explore' AND a.state = 'running') AS running,
               (SELECT count(DISTINCT e.artifact_digest) FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'screen') AS checked,
               (SELECT count(DISTINCT e.artifact_digest) FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'screen' AND e.verdict = 'pass') AS passed,
               (SELECT e.verdict = 'pass' FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1) AS graded,
               (SELECT (e.metrics->'visible'->>'tested')::boolean FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1) AS tested,
               EXISTS (SELECT 1 FROM chat_messages m WHERE m.job_id = j.id) AS typed
        FROM jobs j WHERE j.tenant = %s ORDER BY j.created_at DESC, j.id LIMIT %s
        """, (tenant, limit)).fetchall()
    return [{"job_id": str(r["id"]), "name": job_name(r["task_path"]), "state": r["state"],
             "outcome": r["outcome"], "reason": r["outcome_reason"], "strategy": r["strategy"],
             "agent": r["agent"], "created_at": r["created_at"].isoformat(), "deadline": r["deadline"].isoformat(),
             "cap_micros": int(r["cap_micros"]), "spent_micros": int(r["spent"]),
             "cancel_requested": r["cancel_requested_at"] is not None,
             "sessions": r["sessions"], "running_sessions": r["running"],
             "checked": r["checked"], "passed": r["passed"], "graded": r["graded"],
             "typed": r["typed"], "tested": r["tested"]} for r in rows]


def world(conn: psycopg.Connection, tenant: str, now: datetime) -> dict:
    """The newest swarms, oldest first, each with its agents: what the graph is drawn from. Only
    states, times and links; no prompt, summary, patch or grade detail. Call it in a REPEATABLE
    READ transaction."""
    total = conn.execute("SELECT count(*) AS n FROM jobs WHERE tenant = %s", (tenant,)).fetchone()["n"]
    rows = conn.execute(
        """
        SELECT j.id, j.task_path, j.state, j.outcome, j.outcome_reason, j.strategy, j.created_at,
               j.cancel_requested_at, m.chat_id, x.name AS experiment,
               COALESCE((SELECT sum(amount_micros) FROM ledger l
                         WHERE l.job_id = j.id AND l.entry_type = 'charge'), 0) AS spent,
               (SELECT (e.metrics->'visible'->>'tested')::boolean FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1) AS tested,
               (SELECT min(o.created_at) FROM outbox o
                WHERE o.payload->>'job_id' = j.id::text AND o.topic = 'job.closed') AS closed_at
        FROM jobs j
        LEFT JOIN chat_messages m ON m.job_id = j.id
        LEFT JOIN experiment_tries t ON t.job_id = j.id
        LEFT JOIN experiment_runs r ON r.id = t.run_id
        LEFT JOIN experiments x ON x.id = r.experiment_id
        WHERE j.tenant = %s ORDER BY j.created_at DESC, j.id DESC LIMIT %s
        """, (tenant, WORLD_LIMIT)).fetchall()[::-1]
    ids = [r["id"] for r in rows]
    found = conn.execute(
        """
        SELECT a.id, a.job_id, a.state, a.created_at, t.role, t.source, t.parent_digest,
               CASE WHEN a.state = 'succeeded' THEN NULLIF(a.output_digest, '') END AS patch,
               (SELECT e.verdict FROM evidence e WHERE e.job_id = a.job_id AND e.stage = 'screen'
                AND e.artifact_digest = a.output_digest ORDER BY e.id DESC LIMIT 1) AS verdict,
               (SELECT max(o.created_at) FROM outbox o WHERE o.payload->>'job_id' = a.job_id::text
                AND o.payload->>'attempt_id' = a.id::text
                AND o.topic IN ('attempt.succeeded', 'attempt.lost')) AS ended_at
        FROM attempts a JOIN tasks t ON t.id = a.task_id
        WHERE a.job_id = ANY(%s) AND t.kind = 'explore' ORDER BY a.created_at, a.id
        """, (ids,)).fetchall()
    maker: dict[tuple[UUID, str], str] = {}     # who first handed in a patch, in each swarm
    for a in sorted((a for a in found if a["patch"]), key=lambda a: a["ended_at"] or now):
        maker.setdefault((a["job_id"], a["patch"]), str(a["id"]))
    agents: dict[UUID, list[dict]] = {i: [] for i in ids}
    for a in found:
        agents[a["job_id"]].append({
            "id": str(a["id"]), "name": names.agent_name(len(agents[a["job_id"]])), "role": a["role"], "source": a["source"], "state": a["state"],
            "started_at": _iso(a["created_at"]), "ended_at": _iso(a["ended_at"]),
            "patch": a["patch"] is not None, "verdict": a["verdict"] if a["patch"] else None,
            "built_on": maker.get((a["job_id"], a["parent_digest"]))})
    return {"now": _iso(now), "total": total, "swarms": [
        {"job_id": str(r["id"]), "name": job_name(r["task_path"]), "state": r["state"], "outcome": r["outcome"],
         "reason": r["outcome_reason"], "strategy": r["strategy"], "created_at": _iso(r["created_at"]),
         "closed_at": _iso(r["closed_at"]), "spent_micros": int(r["spent"]),
         "cancel_requested": r["cancel_requested_at"] is not None, "typed": r["chat_id"] is not None,
         "tested": r["tested"], "chat_id": str(r["chat_id"]) if r["chat_id"] else None,
         "experiment": r["experiment"], "agents": agents[r["id"]]} for r in rows]}


def job_detail(conn: psycopg.Connection, job: dict, task: Task | None, objects: ObjectStore,
               now: datetime) -> dict:
    """`job` is the jobs row; `task` is None if its folder cannot be read any more. Call it in a
    REPEATABLE READ transaction (see snapshot)."""
    jid: UUID = job["id"]
    the_bill = bill.itemise(conn, jid)
    lines = {x.attempt_id: x for x in the_bill.lines}
    events = conn.execute(
        "SELECT id, topic, payload, created_at FROM outbox WHERE payload->>'job_id' = %s ORDER BY id",
        (str(jid),)).fetchall()
    ended = {e["payload"]["attempt_id"]: e for e in events
             if e["topic"] in ("attempt.succeeded", "attempt.lost")}
    calls: dict[UUID, list[dict]] = {}
    for r in conn.execute(
            """
            SELECT u.id, u.attempt_id, u.model, u.input_tokens, u.output_tokens, u.cache_read_tokens,
                   u.cache_write_tokens, u.cost_micros, u.estimated,
                   COALESCE(g.created_at, u.created_at) AS started_at, u.created_at AS ended_at
            FROM usage_events u JOIN attempts a ON a.id = u.attempt_id
            LEFT JOIN gateway_reservations g ON g.id::text = u.provider_request_id
            WHERE a.job_id = %s AND NOT u.shadow ORDER BY started_at, u.id
            """, (jid,)).fetchall():
        calls.setdefault(r["attempt_id"], []).append({
            "model": r["model"], "started_at": _iso(r["started_at"]), "ended_at": _iso(r["ended_at"]),
            "input_tokens": r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"],
            "output_tokens": r["output_tokens"], "cost_micros": int(r["cost_micros"]),
            "estimated": r["estimated"]})
    for r in conn.execute(     # calls on their way to the provider now
            "SELECT attempt_id, model, created_at FROM gateway_reservations "
            "WHERE job_id = %s AND settled_at IS NULL ORDER BY created_at, id", (jid,)).fetchall():
        calls.setdefault(r["attempt_id"], []).append({
            "model": r["model"], "started_at": _iso(r["created_at"]), "ended_at": None, "input_tokens": 0,
            "output_tokens": 0, "cost_micros": 0, "estimated": False})

    called = names.of_job(conn, jid)
    steps, doing = activity.of_attempts(conn, list(called)), vitals.of_attempts(conn, list(called))
    attempts = []
    for a in conn.execute(
            """
            SELECT a.id, a.state, a.epoch, a.supplier, a.created_at, a.output_digest, a.result,
                   t.kind, t.role, t.lane, t.wave, t.source, t.parent_digest, t.told,
                   (SELECT ja.digest FROM job_artifacts ja WHERE ja.producing_attempt_id = a.id
                    AND ja.kind = 'handoff' ORDER BY ja.created_at DESC LIMIT 1) AS handoff_digest
            FROM attempts a JOIN tasks t ON t.id = a.task_id
            WHERE a.job_id = %s ORDER BY a.created_at, a.id
            """, (jid,)).fetchall():
        line, res, end = lines[a["id"]], a["result"] or {}, ended.get(str(a["id"]))
        lost = a["state"] == "lost"
        out = {
            "id": str(a["id"]), "kind": a["kind"], "role": a["role"], "lane": a["lane"], "wave": a["wave"],
            "source": a["source"], "state": a["state"], "epoch": a["epoch"],
            "started_at": _iso(a["created_at"]), "ended_at": _iso(end["created_at"]) if end else None,
            "lost_reason": end["payload"].get("reason") if lost and end else None,
            "parent_digest": a["parent_digest"],
            "charged_micros": line.charged, "held_micros": line.hold - line.charged - line.released,
            "shadow_micros": line.shadow_micros, "calls": calls.get(a["id"], []),
        }
        if a["kind"] == "explore":   # a grade's result holds hidden-test details: never copied
            out |= {"name": called[a["id"]], "steps": steps.get(a["id"], []),
                    "vitals": doing.get(a["id"], {}), "told": a["told"] or {},
                    "patch_digest": (a["output_digest"] or None) if a["state"] == "succeeded" else None,
                    "ended_by": res.get("ended_by"), "cli_ok": res.get("cli_ok"),
                    "summary": res.get("summary") or "", "error": res.get("error"),
                    "notes": _notes(objects, a["handoff_digest"])}
        attempts.append(out)

    frozen = conn.execute("SELECT parent_digest FROM tasks WHERE job_id = %s AND kind = 'grade' "
                          "ORDER BY created_at, id LIMIT 1", (jid,)).fetchone()
    evidence = conn.execute("SELECT artifact_digest, stage, verdict, metrics, created_at FROM evidence "
                            "WHERE job_id = %s ORDER BY id", (jid,)).fetchall()
    base = conn.execute("SELECT created_at FROM job_baselines WHERE job_id = %s", (jid,)).fetchone()
    typed = conn.execute("SELECT chat_id, text FROM chat_messages WHERE job_id = %s", (jid,)).fetchone()
    checks = [_evidence(e) for e in evidence]
    return {
        "name": job_name(job["task_path"]), "kind": task.kind if task else None,
        # a typed task's prompt also repeats the conversation: show only what was asked now
        "goal": clip(typed["text"] if typed else task.prompt if task else "", GOAL_CHARS),
        "chat_id": str(typed["chat_id"]) if typed else None,
        "target_ratio": task.perf.target_ratio if task and task.perf else None,
        "mem_ratio_max": task.perf.mem_ratio_max if task and task.perf else None,
        "max_sessions": (job["settings"] or {}).get("max_sessions"),
        "now": _iso(now), "baseline_at": _iso(base["created_at"]) if base else None,
        "reserve_left_micros": the_bill.reserve_held - the_bill.reserve_released,
        "held_micros": sum(x["held_micros"] for x in attempts),
        "shadow_micros": the_bill.shadow_total,
        "attempts": attempts,
        "evidence": checks,
        "messages": messages(attempts, checks, events, job),
        "frozen_digest": frozen["parent_digest"] if frozen else None,
        "events": [{"id": e["id"], "topic": e["topic"], "at": _iso(e["created_at"]),
                    "payload": {k: v for k, v in e["payload"].items() if k != "job_id"}} for e in events],
    }


def messages(attempts: list[dict], checks: list[dict], events: list[dict], job: dict) -> list[dict]:
    """Who told whom what, oldest first. Agents never talk to each other directly: the swarm hands one agent's
    changes and notes on to the next. `from` and `to` are agents' ids; None is the swarm, "you" the person.
    `of`: whose changes or notes come along."""
    team = [a for a in attempts if a["kind"] == "explore"]
    names_, passed = {a["id"]: a["name"] for a in team}, {}
    maker: dict[str, str] = {}
    for a in sorted((a for a in team if a["patch_digest"]), key=lambda a: a["ended_at"] or ""):
        maker.setdefault(a["patch_digest"], a["id"])
    for c in checks:
        if c["stage"] == "screen":
            passed.setdefault(c["digest"], c["verdict"] == "pass")
    out: list[dict] = []
    times: dict[str, int] = {}

    def say(at: str | None, kind: str, a: str | None, b: str | None, text: str, of: list[str] = (), good: bool | None = None) -> None:
        if at:
            key = f"{kind}/{a or ''}/{b or ''}"         # stays the same while more are added
            times[key] = times.get(key, 0) + 1
            out.append({"id": f"{key}/{times[key]}", "at": at, "kind": kind, "from": a, "to": b, "text": clip(text, 300),
                        "of": list(of), "good": good})

    for a in team:
        start = maker.get(a["parent_digest"] or "")
        notes = [i for i in a["told"].get("notes_from", []) if i in names_]
        brief = a["told"].get("brief") or ("only make a plan" if a["role"] == "plan" else "do it" if not start else
                                           "check this result and finish it" if passed.get(a["parent_digest"]) else "improve this result")
        along = ([f"{names_[start]}'s changes"] if start else []) + ([f"notes from {_and([names_[i] for i in notes])}"] if notes else [])
        say(a["started_at"], "task", None, a["id"], brief + (f", with {_and(along)}" if along else ""), [x for x in dict.fromkeys([start, *notes]) if x])
        if a["state"] == "succeeded":
            what = ("changes and notes" if a["notes"] else "changes") if a["patch_digest"] else \
                "a plan" if a["role"] == "plan" else "notes, no changes" if a["notes"] else "no changes"
            say(a["ended_at"], "done", a["id"], None, what)
        elif a["state"] == "lost":
            say(a["ended_at"], "lost", a["id"], None, a["lost_reason"] or a["ended_by"] or "")
    for c in checks:
        if c["stage"] == "screen" and (to := maker.get(c["digest"])):
            good = c["verdict"] == "pass"
            say(c["at"], "check", None, to, "" if good else why(c), good=good)
    end = next((e for e in events if e["topic"] == "job.closed"), None)
    if end:
        best = next((a["parent_digest"] for a in attempts if a["kind"] == "grade"), None)
        by = maker.get(best or "") if job["outcome"] in ("accepted", "inconclusive") else None
        say(_iso(end["created_at"]), "result", None, "you", job["outcome"] or "", [by] if by else [], job["outcome"] == "accepted")
    return sorted(out, key=lambda m: datetime.fromisoformat(m["at"]))


def why(check: dict) -> str:
    """Why changes did not pass, from the public part of their check."""
    if check["verdict"].startswith("error:"):
        return "the check itself failed"
    for name in ("gate", "build", "visible", "perf"):
        d = check["stages"].get(name) or {}
        if d.get("reason"):
            return str(d["reason"])
        if bad := (d.get("failures") or 0) + (d.get("errors") or 0):
            return f"{bad} of {d.get('executed') or bad} tests fail"
    return check["verdict"].removeprefix("rejected:").replace("_", " ")


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def patch_bytes(conn: psycopg.Connection, job_id: UUID, digest: str, objects: ObjectStore) -> bytes | None:
    """A patch this job produced; None if it did not produce it or the object is gone."""
    if conn.execute("SELECT 1 FROM job_artifacts WHERE job_id = %s AND digest = %s AND kind = 'patch'",
                    (job_id, digest)).fetchone() is None:
        return None
    try:
        return objects.get(digest)
    except (MissingObject, CorruptObject, ValueError, OSError):
        return None


def patched_tree(task: Task, patch: bytes) -> bytes | None:
    """The task's project with `patch` applied, as a tar; None if it does not apply. The project's
    own files only: hidden tests are never part of it."""
    return gate.build_candidate(repo_path(task), task.base_commit, patch, ("**",), ()).archive


def file_in(tree: bytes, path: str) -> bytes | None:
    """A regular file of the tree, looked up by name: nothing is unpacked."""
    with tarfile.open(fileobj=io.BytesIO(tree)) as tar:
        for m in tar:
            if m.name == path and m.isreg():
                return tar.extractfile(m).read()
    return None


def as_zip(tree: bytes, folder: str) -> bytes:
    """The tree's regular files as a zip with everything under `folder` (links are left out)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(tree)) as tar, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for m in tar:
            if m.isreg():
                info = zipfile.ZipInfo(f"{folder}/{m.name}")
                info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, (0o100000 | m.mode) << 16
                z.writestr(info, tar.extractfile(m).read())
    return out.getvalue()


def _evidence(e: dict) -> dict:
    metrics: dict[str, Any] = e["metrics"] or {}
    screen = e["stage"] == "screen"
    stages = {}
    for name, d in metrics.items():
        if screen and isinstance(d, dict):
            stages[name] = {k: d[k] for k in SCREEN_STAGE_KEYS if d.get(k) is not None}
    return {"digest": e["artifact_digest"], "stage": e["stage"], "verdict": e["verdict"],
            "at": _iso(e["created_at"]), "stages": stages}


def _notes(objects: ObjectStore, digest: str | None) -> str:
    return clip(_read(objects, digest) or "", NOTES_CHARS) if digest else ""


def _read(objects: ObjectStore, digest: str) -> str | None:
    try:
        return objects.get(digest).decode("utf-8", "replace")
    except (MissingObject, CorruptObject, ValueError, OSError):
        return None


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t is not None else None
