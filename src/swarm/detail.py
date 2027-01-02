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

from swarm import activity, bill, card, chats, findings, gate, names, orchestrator, sources, strategies, talk, vitals
from swarm.grader import repo_path
from swarm.objects import CorruptObject, MissingObject, ObjectStore
from swarm.tasks import Task, TaskError, load_task

LIST_LIMIT = 200
WORLD_LIMIT = 500
NOTES_CHARS = 8_000
GOAL_CHARS = 1_200
SCREEN_STAGE_KEYS = ("reason", "expected", "executed", "failures", "errors", "skipped", "outcome", "tested",
                     "median_ratio", "ci_low", "ci_high", "mem_ratio", "pairs", "error",
                     "ok", "list", "started", "url", "requirements")       # version 0.2: environment, checks, app, proof
CHECK_KEYS = ("name", "ok", "before", "changed_by_patch")
NO_AGENT = ("reply", *names.HELPERS)         # turns that are not counted as an agent's work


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
                WHERE a.job_id = j.id AND t.kind = 'explore' AND t.role <> ALL(%s)) AS sessions,
               (SELECT count(*) FROM attempts a JOIN tasks t ON t.id = a.task_id
                WHERE a.job_id = j.id AND t.kind = 'explore' AND t.role <> ALL(%s) AND a.state = 'running') AS running,
               (SELECT count(DISTINCT e.artifact_digest) FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'screen') AS checked,
               (SELECT count(DISTINCT e.artifact_digest) FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'screen' AND e.verdict = 'pass') AS passed,
               (SELECT e.verdict = 'pass' FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1) AS graded,
               (SELECT (e.metrics->'visible'->>'tested')::boolean FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1) AS tested,
               m.chat_id, c.title, c.folder
        FROM jobs j LEFT JOIN chat_messages m ON m.job_id = j.id LEFT JOIN chats c ON c.id = m.chat_id
        WHERE j.tenant = %s ORDER BY j.created_at DESC, j.id LIMIT %s
        """, (list(NO_AGENT), list(NO_AGENT), tenant, limit)).fetchall()
    return [{"job_id": str(r["id"]), "name": job_name(r["task_path"]), "state": r["state"],
             "outcome": r["outcome"], "reason": r["outcome_reason"], "strategy": r["strategy"],
             "agent": r["agent"], "created_at": r["created_at"].isoformat(), "deadline": r["deadline"].isoformat(),
             "cap_micros": int(r["cap_micros"]), "spent_micros": int(r["spent"]),
             "cancel_requested": r["cancel_requested_at"] is not None,
             "sessions": r["sessions"], "running_sessions": r["running"],
             "checked": r["checked"], "passed": r["passed"], "graded": r["graded"],
             "typed": r["chat_id"] is not None, "tested": r["tested"], "chat_id": str(r["chat_id"]) if r["chat_id"] else None,
             "project": chats.name_of(r) if r["chat_id"] else None} for r in rows]


def world(conn: psycopg.Connection, tenant: str, now: datetime) -> dict:
    """The newest swarms, oldest first, each with its agents: what the lists and the graph are drawn from. A project is
    one swarm, whose rounds are jobs; a job that belongs to no project is one, too, with itself as its only round. Only
    states, times, links and the first words of a message; no summary, patch or grade detail. Call it in a REPEATABLE READ
    transaction."""
    total = conn.execute("SELECT (SELECT count(*) FROM jobs j WHERE j.tenant = %(t)s AND NOT EXISTS (SELECT 1 FROM chat_messages m WHERE m.job_id = j.id)) "
                         "+ (SELECT count(DISTINCT m.chat_id) FROM jobs j JOIN chat_messages m ON m.job_id = j.id WHERE j.tenant = %(t)s) AS n",
                         {"t": tenant}).fetchone()["n"]
    rows = conn.execute(
        """
        SELECT j.id, j.task_path, j.state, j.outcome, j.outcome_reason, j.strategy, j.created_at,
               j.cancel_requested_at, m.chat_id, m.text, m.to_agent, c.title, c.folder, x.name AS experiment,
               COALESCE((SELECT sum(amount_micros) FROM ledger l
                         WHERE l.job_id = j.id AND l.entry_type = 'charge'), 0) AS spent,
               (SELECT (e.metrics->'visible'->>'tested')::boolean FROM evidence e
                WHERE e.job_id = j.id AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1) AS tested,
               (SELECT min(o.created_at) FROM outbox o
                WHERE o.payload->>'job_id' = j.id::text AND o.topic = 'job.closed') AS closed_at
        FROM jobs j
        LEFT JOIN chat_messages m ON m.job_id = j.id
        LEFT JOIN chats c ON c.id = m.chat_id
        LEFT JOIN experiment_tries t ON t.job_id = j.id
        LEFT JOIN experiment_runs r ON r.id = t.run_id
        LEFT JOIN experiments x ON x.id = r.experiment_id
        WHERE j.tenant = %s ORDER BY j.created_at DESC, j.id DESC LIMIT %s
        """, (tenant, WORLD_LIMIT)).fetchall()[::-1]
    ids = [r["id"] for r in rows]
    found = conn.execute(
        """
        SELECT a.id, a.job_id, a.state, a.created_at, t.role, t.source, t.parent_digest, t.told, t.agent_id, g.kind, g.nth, g.name,
               g.retired_at IS NOT NULL AS retired,
               CASE WHEN a.state = 'succeeded' AND t.role NOT IN ('proof', 'check') THEN NULLIF(a.output_digest, '') END AS patch,
               (SELECT e.verdict FROM evidence e WHERE e.job_id = a.job_id AND e.stage = 'screen'
                AND e.artifact_digest = a.output_digest ORDER BY e.id DESC LIMIT 1) AS verdict,
               (SELECT max(o.created_at) FROM outbox o WHERE o.payload->>'job_id' = a.job_id::text
                AND o.payload->>'attempt_id' = a.id::text
                AND o.topic IN ('attempt.succeeded', 'attempt.lost')) AS ended_at
        FROM attempts a JOIN tasks t ON t.id = a.task_id LEFT JOIN agents g ON g.id = t.agent_id
        WHERE a.job_id = ANY(%s) AND t.kind IN ('explore', 'merge') ORDER BY a.created_at, a.id
        """, (ids,)).fetchall()
    tester = names.testers(conn, ids)
    maker: dict[tuple[UUID, str], str] = {}     # who first handed in a patch, in each round
    for a in sorted((a for a in found if a["patch"]), key=lambda a: a["ended_at"] or now):
        maker.setdefault((a["job_id"], a["patch"]), str(a["agent_id"] or a["id"]))
    turns: dict[UUID, list[dict]] = {i: [] for i in ids}
    for a in found:
        turns[a["job_id"]].append(a)
    swarms: dict[UUID, dict] = {}
    for r in rows:
        key = r["chat_id"] or r["id"]
        one = {"job_id": str(r["id"]), "text": _first_line(r["text"]) if r["text"] else job_name(r["task_path"]), "state": r["state"],
               "outcome": r["outcome"], "reason": r["outcome_reason"], "strategy": r["strategy"], "created_at": _iso(r["created_at"]),
               "closed_at": _iso(r["closed_at"]), "tested": r["tested"], "cancel_requested": r["cancel_requested_at"] is not None,
               "agents": list(dict.fromkeys(str(a["agent_id"] or a["id"]) for a in turns[r["id"]] if a["role"] not in NO_AGENT))}
        s = swarms.pop(key, None) or {"created_at": one["created_at"], "spent_micros": 0, "rounds": [], "agents": {}}
        s["agents"] = {k: a for k, a in s["agents"].items() if a["role"] not in names.HELPERS}      # those of the latest round only
        s |= {k: v for k, v in one.items() if k not in ("text", "agents", "created_at")}         # of the latest round
        s |= {"id": str(key), "name": chats.name_of(r) if r["chat_id"] else job_name(r["task_path"]), "folder": r["folder"],
              "typed": r["chat_id"] is not None, "chat_id": str(r["chat_id"]) if r["chat_id"] else None, "experiment": r["experiment"],
              "spent_micros": s["spent_micros"] + int(r["spent"])}
        s["rounds"].append(one)
        for a in turns[r["id"]]:
            aid = str(a["agent_id"] or a["id"])
            old = s["agents"].get(aid)
            if a["role"] == "reply" and old:        # it only answers another agent: what it did last is what stays of it
                now_ = {"role": "route" if old["role"] == "route" else "reply", "state": a["state"], "ended_at": None, "attempt_id": str(a["id"]), "job_id": str(a["job_id"])} if a["state"] == "running" else {}
                s["agents"][aid] = old | now_ | {"worked": old["worked"] + [[_iso(a["created_at"]), _iso(a["ended_at"])]]}
                continue
            parts = [maker[a["job_id"], x] for x in (a["told"] or {}).get("joins", []) if (a["job_id"], x) in maker]
            by = parts[0] if parts else maker.get((a["job_id"], a["parent_digest"]))
            s["agents"][aid] = {
                "id": aid, "name": names.called(a["kind"], a["nth"], a["name"]) if a["kind"] else names.helper(a["role"], tester.get(a["job_id"])) or names.agent_name(sum(
                    x["role"] not in names.HELPERS for x in s["agents"].values())),
                "role": a["role"], "source": a["source"], "state": a["state"], "retired": bool(a["retired"]),
                "started_at": old["started_at"] if old else _iso(a["created_at"]), "ended_at": _iso(a["ended_at"]),
                "worked": (old["worked"] if old else []) + [[_iso(a["created_at"]), _iso(a["ended_at"])]],       # each turn
                "patch": a["patch"] is not None, "verdict": a["verdict"] if a["patch"] else None,
                "built_on": by if by != aid else None, "joins": parts,
                "attempt_id": str(a["id"]), "job_id": str(a["job_id"]), "turns": (old["turns"] if old else 0) + 1}
        swarms[key] = s                         # the one that was active last comes last
    return {"now": _iso(now), "total": total, "swarms": [
        s | {"agents": sorted(s["agents"].values(), key=lambda a: a["role"] != "route")} for s in swarms.values()]}


def _steps(steps: list[dict], role: str) -> list[dict]:
    """Without the orchestrator's plan, which is not for people; what it said is in its summary."""
    return steps if role != "route" else [s for s in steps if s["kind"] != "say" or "```swarm" not in s["text"] + s.get("output", "")]


def _goal(task_path: str) -> str:
    try:
        return clip(load_task(task_path).prompt, GOAL_CHARS)
    except (TaskError, OSError):
        return ""


def _first_line(text: str) -> str:
    return clip(next((x.strip() for x in text.splitlines() if x.strip()), ""), 200)


TURNS_SHOWN = 12


def agent(conn: psycopg.Connection, tenant: str, agent_id: UUID, now: datetime) -> dict | None:
    """One of a project's agents: what a person sees when they open it. Its last turns, oldest first, each with the task,
    the steps with what commands printed, and its words at the end; and the person's messages to it."""
    g = conn.execute("SELECT g.*, c.title, c.folder, c.merged_into, c.fresh_from FROM agents g JOIN chats c ON c.id = g.chat_id WHERE g.id = %s AND c.tenant = %s",
                     (agent_id, tenant)).fetchone()
    alone = None if g else conn.execute(        # a turn that is no agent's of a project: of a job without one, or a helper's (names.HELPERS)
        "SELECT a.job_id, t.source, j.task_path, c.title, c.folder, m.chat_id FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id "
        "LEFT JOIN chat_messages m ON m.job_id = j.id LEFT JOIN chats c ON c.id = m.chat_id "
        "WHERE a.id = %s AND j.tenant = %s AND t.kind IN ('explore', 'merge')", (agent_id, tenant)).fetchone()
    if g is None and alone is None:
        return None
    rows = conn.execute(
        """
        SELECT a.id, a.job_id, a.state, a.created_at, a.output_digest, a.result, t.role, t.source, t.told, t.parent_digest, m.text AS asked, m.to_agent,
               j.settings, j.auth_mode, j.agent, j.model,
               (SELECT e.verdict FROM evidence e WHERE e.job_id = a.job_id AND e.stage = 'screen'
                AND e.artifact_digest = a.output_digest ORDER BY e.id DESC LIMIT 1) AS verdict,
               (SELECT max(o.created_at) FROM outbox o WHERE o.payload->>'job_id' = a.job_id::text AND o.payload->>'attempt_id' = a.id::text
                AND o.topic IN ('attempt.succeeded', 'attempt.lost')) AS ended_at,
               (SELECT o.payload->>'reason' FROM outbox o WHERE o.payload->>'job_id' = a.job_id::text AND o.topic = 'attempt.lost'
                AND o.payload->>'attempt_id' = a.id::text ORDER BY o.id LIMIT 1) AS lost_reason
        FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id LEFT JOIN chat_messages m ON m.job_id = a.job_id
        WHERE t.agent_id = %(a)s OR (%(one)s AND a.id = %(a)s) ORDER BY a.created_at DESC, a.id LIMIT %(n)s
        """, {"a": agent_id, "one": g is None, "n": TURNS_SHOWN}).fetchall()[::-1]
    ids = [r["id"] for r in rows]
    steps, doing, words = activity.of_attempts(conn, ids, output=True), vitals.of_attempts(conn, ids), talk.of_attempts(conn, ids)
    noted = findings.of_attempts(conn, ids)
    turns = []
    for r in rows:
        res, told = r["result"] or {}, r["told"] or {}
        asked = r["role"] == "route" or r["role"] != "reply" and r["to_agent"] == agent_id and not told.get("brief", "").startswith("repair")   # their words are its task
        done = r["state"] == "succeeded" and r["role"] not in ("proof", "check")        # their changes are thrown away
        turns.append({
            "id": str(r["id"]), "job_id": str(r["job_id"]), "state": r["state"], "role": r["role"], "source": r["source"],
            "cli": next((s.agent for s in sources.job_sources(r) if s.name == r["source"]), ""),
            "started_at": _iso(r["created_at"]), "ended_at": _iso(r["ended_at"]), "ended_by": res.get("ended_by"), "lost_reason": r["lost_reason"],
            "from": "you" if asked else "orchestrator" if told.get("task") else "swarm",
            "task": (r["asked"] or "") if asked else told.get("task") or told.get("brief") or (_goal(alone["task_path"]) if alone else ""),
            "summary": orchestrator.without_plan(res.get("summary") or ""), "error": res.get("error"),
            "patch_digest": (r["output_digest"] or None) if done else None, "parent_digest": r["parent_digest"], "verdict": r["verdict"] if done else None,
            "told": {k: told[k] for k in ("model", "effort", "by") if told.get(k)}, "vitals": doing.get(r["id"], {}), "steps": _steps(steps.get(r["id"], []), r["role"]),
            "said": words[r["id"]], "noted": noted[r["id"]]})
    said = conn.execute(f"SELECT m.*, {chats.WAITS} AS waits, 'worker' AS kind, 0 AS nth, NULL AS name FROM chat_messages m WHERE m.to_agent = %(a)s "
                        "OR (m.to_agent IS NULL AND m.chat_id = %(c)s AND m.position > %(p)s) ORDER BY m.position DESC LIMIT 50",
                        {"a": agent_id, "c": g["chat_id"] if g and g["kind"] == "orchestrator" else None,
                         "p": g["fresh_from"] if g and g["retired_at"] is None else 0}).fetchall()[::-1]
    out = {"id": str(agent_id), "now": _iso(now), "working": any(t["state"] == "running" for t in turns), "turns": turns,
           "messages": [{k: v for k, v in chats.message(m).items() if k not in ("to", "to_name")} for m in said]}
    if g is None:
        return out | {"chat_id": None, "project": chats.name_of(alone) if alone["chat_id"] else job_name(alone["task_path"]), "folder": None, "kind": "worker",
                      "name": names.of_job(conn, alone["job_id"]).get(agent_id, ""), "source": alone["source"], "remembers": False, "can_talk": False}
    return out | {"chat_id": str(g["merged_into"] or g["chat_id"]), "project": chats.name_of(g), "folder": g["folder"], "kind": g["kind"],
                  "name": names.called(g["kind"], g["nth"], g["name"]), "source": g["source"], "remembers": bool(g["session"]), "can_talk": g["retired_at"] is None}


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
    attempts, turns = [], []
    for a in conn.execute(
            """
            SELECT a.id, a.state, a.epoch, a.supplier, a.created_at, a.output_digest, a.result,
                   t.kind, t.role, t.lane, t.wave, t.source, t.parent_digest, t.told, t.agent_id,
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
        if a["kind"] in ("explore", "merge"):   # a grade's result holds hidden-test details: never copied
            out |= {"name": called[a["id"]], "agent_id": str(a["agent_id"]) if a["agent_id"] else None, "steps": _steps(steps.get(a["id"], []), a["role"]),
                    "vitals": doing.get(a["id"], {}), "told": a["told"] or {},
                    "patch_digest": (a["output_digest"] or None) if a["state"] == "succeeded" and a["role"] not in ("proof", "check") else None,
                    "ended_by": res.get("ended_by"), "cli_ok": res.get("cli_ok"),
                    "summary": orchestrator.without_plan(res.get("summary") or ""), "error": res.get("error"),
                    "notes": _notes(objects, a["handoff_digest"])}
        attempts.append(out)
        if a["kind"] == "explore" and a["role"] != "reply" and a["agent_id"]:
            turns.append((a["role"], res.get("summary") or ""))

    frozen = conn.execute("SELECT parent_digest FROM tasks WHERE job_id = %s AND kind = 'grade' "
                          "ORDER BY created_at, id LIMIT 1", (jid,)).fetchone()
    evidence = conn.execute("SELECT artifact_digest, stage, verdict, metrics, created_at FROM evidence "
                            "WHERE job_id = %s ORDER BY id", (jid,)).fetchall()
    base = conn.execute("SELECT created_at FROM job_baselines WHERE job_id = %s", (jid,)).fetchone()
    typed = conn.execute("SELECT m.chat_id, m.text, m.facts, m.to_agent, c.title, c.folder FROM chat_messages m JOIN chats c ON c.id = m.chat_id "
                         "WHERE m.job_id = %s", (jid,)).fetchone()
    told = conn.execute("SELECT m.text, m.told_at, m.attempt_id FROM chat_messages m JOIN attempts a ON a.id = m.attempt_id "
                        "WHERE a.job_id = %s AND m.told_at IS NOT NULL ORDER BY m.position", (jid,)).fetchall()
    checks = [_evidence(e) for e in evidence]
    return {
        "name": job_name(job["task_path"]), "kind": task.kind if task else None,
        # a typed task's prompt also repeats the conversation: show only what was asked now
        "goal": clip(typed["text"] if typed else task.prompt if task else "", GOAL_CHARS),
        "chat_id": str(typed["chat_id"]) if typed else None, "project": chats.name_of(typed) if typed else None,
        "facts": typed["facts"] if typed else {},
        "target_ratio": task.perf.target_ratio if task and task.perf else None,
        "mem_ratio_max": task.perf.mem_ratio_max if task and task.perf else None,
        "max_sessions": most if (most := (job["settings"] or {}).get("max_sessions")) != strategies.NO_LIMIT else None,
        "now": _iso(now), "baseline_at": _iso(base["created_at"]) if base else None,
        "reserve_left_micros": the_bill.reserve_held - the_bill.reserve_released,
        "held_micros": sum(x["held_micros"] for x in attempts),
        "shadow_micros": the_bill.shadow_total,
        "attempts": attempts,
        "evidence": checks,
        "card": card.of_job(conn, job),
        "messages": messages(attempts, checks, events, job, typed, told, talk.heard(conn, jid)),
        "talk": talk.of_job(conn, jid),
        "questions": list(orchestrator.asked(job["outcome_reason"], turns)),       # to the person, who has to answer them
        "documents": chats.documents_left(conn, jid),         # the design or plan that no result brings into the project: {"digest", "paths"}
        "findings": findings.of_job(conn, jid),
        "frozen_digest": frozen["parent_digest"] if frozen else None,
        "events": [{"id": e["id"], "topic": e["topic"], "at": _iso(e["created_at"]),
                    "payload": {k: v for k, v in e["payload"].items() if k != "job_id"}} for e in events],
    }


HELPS = {"proof": "write a test for each thing that was asked", "check": "check this result, without changing it", "merge": "put the parts together"}
HELPED = {"proof": "tests for what was asked", "check": "what it found"}


def messages(attempts: list[dict], checks: list[dict], events: list[dict], job: dict, asked: dict | None = None,
             told: list[dict] = (), heard: list[dict] = ()) -> list[dict]:
    """Who told whom what, oldest first. The orchestrator gives the agents their tasks, the swarm hands one agent's changes
    and notes on to the next, and what agents write to each other (`heard`, swarm.talk) is of kind `say`, from when it got
    there; an answer, too. A turn in which an agent only answers has no other messages. `from` and `to` are attempts' ids;
    None is the swarm, "you" the person. A `handover` can come from an agent that has no turn in this round: then `from` is
    its own id. `of`: whose changes or notes come along. `asked`: the person's message; `told`: what they wrote to agents
    meanwhile."""
    team = [a for a in attempts if a["kind"] in ("explore", "merge")]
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
            out.append({"id": f"{key}/{times[key]}", "at": at, "kind": kind, "from": a, "to": b, "text": clip(text, talk.MAX_CHARS if kind in ("say", "handover") else 300),
                        "of": list(of), "good": good})

    route = [a for a in team if a["role"] == "route"]
    if asked:
        first = route[0]["id"] if route else next((a["id"] for a in team if asked["to_agent"] and a["agent_id"] == str(asked["to_agent"])), None)
        say(_iso(job["created_at"]), "ask", "you", first, asked["text"])
    for m in told:
        say(_iso(m["told_at"]), "ask", "you", str(m["attempt_id"]), m["text"])
    for m in heard:
        say(_iso(m["told_at"]), "say", str(m["from_attempt"]), str(m["told_attempt"]), m["text"])
    for a in route:
        if a["state"] == "lost":
            say(a["ended_at"], "lost", a["id"], None, a["lost_reason"] or a["ended_by"] or "")
    giver = next((a["id"] for a in reversed(route) if a["state"] == "succeeded"), None)
    for a in team:
        if a["role"] in ("route", "reply"):
            continue
        starts = [maker[x] for x in a["told"].get("joins") or [a["parent_digest"]] if x in maker and maker[x] != a["id"]]
        notes = [i for i in a["told"].get("notes_from", []) if i in names_]
        brief = a["told"].get("brief") or HELPS.get(a["role"]) or ("only make a plan" if a["role"] == "plan" else "do it" if not starts else
                                           "check this result and finish it" if passed.get(a["parent_digest"]) else "improve this result")
        along = ([f"{_and([names_[i] + "'s" for i in starts])} changes"] if starts else []) + ([f"notes from {_and([names_[i] for i in notes])}"] if notes else [])
        say(a["started_at"], "task", None if a["role"] in names.HELPERS else giver, a["id"], brief + (f", with {_and(along)}" if along else ""), list(dict.fromkeys([*starts, *notes])))
        for h in a["told"].get("handed", []):
            say(a["started_at"], "handover", next((x["id"] for x in team if x["agent_id"] == h["agent"]), h["agent"]), a["id"], h["about"])
        if a["state"] == "succeeded":
            what = HELPED[a["role"]] if a["role"] in HELPED else ("changes and notes" if a["notes"] else "changes") if a["patch_digest"] else \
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
        who = next((a for a in reversed(team) if a["state"] == "succeeded" and a["role"] not in NO_AGENT), None) if job["outcome_reason"] == "answered" else None
        if who:
            say(_iso(end["created_at"]), "answer", who["id"], "you", who["summary"])
        else:
            say(_iso(end["created_at"]), "result", None, "you", job["outcome"] or "", [by] if by else [], job["outcome"] == "accepted")
    return sorted(out, key=lambda m: datetime.fromisoformat(m["at"]))


def why(check: dict) -> str:
    """Why changes did not pass, from the public part of their check."""
    if check["verdict"].startswith("error:"):
        return "the check itself failed"
    if check["verdict"] == "rejected:proof":
        return "does not do everything that was asked"
    if check["verdict"] == "rejected:parts":
        return "it is only a part of the work"
    for name in ("gate", "build", "visible", "perf"):
        d = check["stages"].get(name) or {}
        if d.get("reason"):
            return str(d["reason"])
        if bad := (d.get("failures") or 0) + (d.get("errors") or 0):
            return f"{bad} of {d.get('executed') or bad} tests fail"
    if bad := [c["name"] for c in (check["stages"].get("checks") or {}).get("list", []) if not c["ok"] and c["before"] is not False]:
        return f"{_and(bad)} fail{'s' * (len(bad) == 1)}"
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
            if "list" in stages[name]:
                stages[name]["list"] = [{k: c.get(k) for k in CHECK_KEYS} for c in d["list"]]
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
