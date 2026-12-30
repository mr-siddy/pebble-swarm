"""The decision card: what a round's result does of what was asked, and how that is known. Every line comes from a stored
fact; nothing is called proven that no row says so of. It never holds anything of the hidden tests: the evidence has only
the state of each requirement.

`tag` also decides what becomes of the result: a proven or unproven one goes into the person's folder by itself, a failed or
ungraded one waits until they take it."""
from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg

from swarm import requirements
from swarm.objects import CorruptObject, MissingObject, ObjectStore

PROVEN, UNPROVEN, FAILED, UNGRADED = "proven", "unproven", "failed", "ungraded"
PATHS_SHOWN = 100
WORDS_CHARS, WHY_CHARS = 1_200, 300
RISKS_SHOWN = 10
PNG = b"\x89PNG\r\n\x1a\n"
UNDONE = "the part for this was not done"
APART = "the part for this does not fit to the rest, and is not in this result"
NOT_TRIED = {"look": "only you can tell", "test": "no proof was tried", "keeps": "no proof was tried"}


def of_job(conn: psycopg.Connection, job: dict) -> dict[str, Any] | None:
    """`job` is the jobs row. None while the round runs, and if there is no result."""
    if job["state"] != "closed" or job["outcome_reason"] == "answered":
        return None
    jid: UUID = job["id"]
    digest = _result(conn, jid)
    if not digest:
        return None
    grade = _checked(conn, jid, digest, "final")
    last = grade or _checked(conn, jid, digest, "screen") or {}
    seen = last.get("metrics") or {}
    asked, (risks, known) = _requirements(conn, jid, seen.get("proof") or {}), _risks(conn, jid)
    paths = [c["path"] for c in (seen.get("gate") or {}).get("changes") or []]
    return {"tag": _tag(asked, grade and grade["verdict"]),
            "changed": {"files": len(paths), "paths": paths[:PATHS_SHOWN]},
            "requirements": asked, "assumed": _assumed(conn, jid), "risks": risks, "known": known, "checks": _checks(seen, last.get("verdict")),
            "shots": _shots(conn, jid, seen.get("proof") or {}), "left_out": _left_out(conn, jid)}


def failed(conn: psycopg.Connection, job_id: UUID) -> bool:
    """Whether the result of a closed round does not do what was asked, or breaks something."""
    digest = _result(conn, job_id)
    grade = _checked(conn, job_id, digest, "final") if digest else None
    if grade is None:
        return False
    return _tag(_requirements(conn, job_id, (grade["metrics"] or {}).get("proof") or {}), grade["verdict"]) == FAILED


def shot(conn: psycopg.Connection, job_id: UUID, digest: str, objects: ObjectStore) -> bytes | None:
    """A picture of the result; None if it is none of this job's, or no picture."""
    if conn.execute("SELECT 1 FROM job_artifacts WHERE job_id = %s AND digest = %s AND kind = 'shot'", (job_id, digest)).fetchone() is None:
        return None
    try:
        data = objects.get(digest)
    except (MissingObject, CorruptObject, ValueError, OSError):
        return None
    return data if data.startswith(PNG) else None


def _tag(asked: list[dict], verdict: str | None) -> str:
    states = {r["state"] for r in asked}
    if FAILED in states or (verdict or "").startswith("rejected"):
        return FAILED
    if verdict not in ("pass", "inconclusive"):         # none, or the check itself broke down
        return UNGRADED
    return PROVEN if verdict == "pass" and states == {PROVEN} else UNPROVEN


def _result(conn: psycopg.Connection, job_id: UUID) -> str | None:
    row = conn.execute("SELECT parent_digest FROM tasks WHERE job_id = %s AND kind = 'grade' ORDER BY created_at, id LIMIT 1", (job_id,)).fetchone()
    return row["parent_digest"] if row else None


def _checked(conn: psycopg.Connection, job_id: UUID, digest: str, stage: str) -> dict | None:
    return conn.execute("SELECT verdict, metrics FROM evidence WHERE job_id = %s AND artifact_digest = %s AND stage = %s ORDER BY id DESC LIMIT 1",
                        (job_id, digest, stage)).fetchone()


def _assumed(conn: psycopg.Connection, job_id: UUID) -> list[str]:
    """What the orchestrator took for granted."""
    return _texts(requirements.agreed(conn, job_id).get("assumed"))


def _requirements(conn: psycopg.Connection, job_id: UUID, proof: dict) -> list[dict]:
    seen, out = proof.get("requirements") or {}, []
    ends = requirements.agreed(conn, job_id).get("ends") or {}
    for r in conn.execute("SELECT * FROM requirements WHERE job_id = %s ORDER BY number", (job_id,)).fetchall():
        own = seen.get(str(r["number"])) or {}
        state, why, later = r["state"], r["why"], r["settled_by"] not in (None, job_id)
        if state == "open" or later and own.get("state") == FAILED:         # that a later round met it does not mend this result
            state, why = own.get("state") or UNPROVEN, own.get("why") or ""
        elif later:
            why = "a later message settled it" if state == PROVEN else "a later message took it up"
        if state == UNPROVEN and (open_ := next((w for k, w in (("apart", APART), ("undone", UNDONE)) if r["number"] in (ends.get(k) or ())), None)):
            why = open_
        if state == UNPROVEN and not why:
            why = NOT_TRIED[r["proof"]]
        if state == FAILED and why in (r["expect"], r["words"]):         # that is what should be there, not what is
            why = f"expected: {r['expect']}" if r["expect"] else ""
        out.append({"n": r["number"], "words": _clip(r["words"], WORDS_CHARS), "proof": r["proof"], "expect": _clip(r["expect"], WORDS_CHARS),
                    "state": state, "why": _clip(why, WHY_CHARS)})
    return out


def _risks(conn: psycopg.Connection, job_id: UUID) -> tuple[list[str], int]:
    """The risks, and how many of them, from the first on, are not an opinion: what was not done or not checked, as code saw it."""
    rows = conn.execute("SELECT a.result->'limits' AS known, a.result->'risks' AS said FROM attempts a JOIN tasks t ON t.id = a.task_id "
                        "WHERE a.job_id = %s AND t.role = 'check' AND a.state = 'succeeded' ORDER BY a.created_at, a.id", (job_id,)).fetchall()
    ends = _texts((requirements.agreed(conn, job_id).get("ends") or {}).get("risks"))
    known = list(dict.fromkeys([*ends, *(x for r in rows for x in _texts(r["known"]))]))[:RISKS_SHOWN]
    return list(dict.fromkeys([*known, *(x for r in rows for x in _texts(r["said"]))]))[:RISKS_SHOWN], len(known)


def _left_out(conn: psycopg.Connection, job_id: UUID) -> int:
    """Files that git ignores and that stayed behind: the most of any turn, because those of two are often the same."""
    row = conn.execute("SELECT max((a.result->>'left_out')::numeric) AS n FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s "
                       "AND t.role IN ('work', 'merge') AND a.state = 'succeeded' AND jsonb_typeof(a.result->'left_out') = 'number'", (job_id,)).fetchone()
    return int(row["n"] or 0)


def _shots(conn: psycopg.Connection, job_id: UUID, proof: dict) -> list[dict]:
    kept = {r["digest"] for r in conn.execute("SELECT digest FROM job_artifacts WHERE job_id = %s AND kind = 'shot'", (job_id,)).fetchall()}
    shots = proof.get("shots") or {}
    return [{"n": int(n), "digest": shots[n]} for n in sorted(filter(str.isdecimal, shots), key=int) if shots[n] in kept]


def _checks(seen: dict, verdict: str | None) -> list[dict]:
    """What was run on the result, each in a few words. `ok` is None if it says nothing about the result."""
    out: list[dict] = []

    def add(name: str, ok: bool | None, text: str) -> None:
        out.append({"name": name, "ok": ok, "text": _clip(text, WHY_CHARS)})

    if (gate := seen.get("gate") or {}).get("reason"):
        add("rules", False, gate["reason"])
    if (env := seen.get("environment") or {}).get("ok") is False:
        add("packages", None, f"could not be installed: {env.get('reason') or 'no reason given'}")
    for c in (seen.get("checks") or {}).get("list") or []:
        if c.get("changed_by_patch"):
            add(c["name"], None, f"{'ok' if c['ok'] else 'fails'}, but this result changed the command itself")
        elif c.get("lacking"):
            add(c["name"], None, "fails: packages are missing here")
        elif c["ok"]:
            add(c["name"], True, "ok" if c.get("before", True) else "ok, failed before")
        else:
            add(c["name"], None if c.get("before") is False else False, "fails, as before" if c.get("before") is False else "fails")
    if (build := seen.get("build") or {}).get("exit_code") or build.get("reason"):
        add("build", False, build.get("reason") or "fails")
    if (tests := seen.get("visible")) is not None:
        bad, ran, reason = (tests.get("failures") or 0) + (tests.get("errors") or 0), tests.get("executed") or 0, tests.get("reason")
        before = verdict == "inconclusive" or "as in the original code" in (reason or "")
        if tests.get("lacking"):
            add("tests", None, reason)
        elif bad and ran:
            add("tests", None if before else False, f"{bad} of {ran} fail" + (", as before" if before else ""))
        elif reason and (tests.get("tested") is not False or verdict == "rejected:correctness"):
            add("tests", False, reason)
        elif reason or not ran:
            add("tests", None, "cannot run here" if reason else "none to run")
        else:
            add("tests", True, f"{ran} pass")
    if (hidden := seen.get("hidden")) is not None:
        add("hidden tests", bool(hidden.get("passed")), "pass" if hidden.get("passed") else "fail")
    if (perf := seen.get("perf")) is not None and perf.get("outcome"):
        add("speed", perf["outcome"] == "pass", "good enough" if perf["outcome"] == "pass" else str(perf["outcome"]))
    if (started := (seen.get("app") or {}).get("started")) is not None:
        lacking = seen["app"].get("lacking")
        add("app", None if lacking else started, "starts" if started else "does not start" + (": packages are missing here" if lacking else ""))
    return out


def _texts(said: object) -> list[str]:
    """Agents wrote these: only what is text."""
    return [_clip(x, WHY_CHARS) for x in said if isinstance(x, str) and x.strip()] if isinstance(said, list) else []


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"
