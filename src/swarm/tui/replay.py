"""A round of a swarm once more, as it was at some moment: what was recorded, up to that time and nothing after it."""
from __future__ import annotations

from datetime import datetime, timedelta

from swarm.tui import feed

LONGEST_S = 45.0                # a replay goes as fast as it must to take no longer


def span(d: dict) -> tuple[datetime, datetime] | None:
    """When a swarm started, and when the last thing happened in it."""
    times = [d.get("created_at"), *(m["at"] for m in d.get("messages", [])),
             *(a[k] for a in feed.agents(d) for k in ("started_at", "ended_at"))]
    known = [feed.when(t) for t in times if t]
    return (min(known), max(known)) if d.get("created_at") and len(known) > 1 else None


def speed(d: dict) -> float:
    start, end = span(d) or (datetime.min, datetime.min)
    return max(1.0, (end - start).total_seconds() / LONGEST_S)


def at(d: dict, s: dict, t: datetime) -> tuple[dict, dict]:
    """The round `d` and the entry `s` of its swarm in GET /world as they were at `t`. How many tokens an agent had used by then
    was not kept, so they come when it is done."""
    def before(iso: str | None) -> bool:
        return bool(iso) and feed.when(iso) <= t        # type: ignore[operator]

    over = t >= (span(d) or (t, t))[1]
    team = []
    for a in d["attempts"]:
        # who only answers is there from the moment something is said to it
        asked = [m["at"] for m in d.get("messages", []) if m["kind"] == "say" and m["to"] == a["id"]] if a.get("role") == "reply" else []
        if not any(before(x) for x in (a["started_at"], *asked)):
            continue
        steps = [x if before(x.get("ended_at") or x["started_at"]) else x | {"ok": None, "detail": ""}
                 for x in a.get("steps") or [] if before(x["started_at"])]
        ended = a["state"] != "running" and (over or before(a["ended_at"]))
        team.append(a | {"steps": steps} | ({} if ended else {"state": "running", "ended_at": None, "patch_digest": None, "summary": "",
                                                              "notes": "", "error": None, "vitals": {}}))
    now = t.isoformat()
    then = d | {"now": now, "attempts": team, "messages": [m for m in d.get("messages", []) if before(m["at"])],
                "evidence": [e for e in d.get("evidence", []) if over or before(e.get("at"))]}
    turn = {a.get("agent_id") or a["id"]: a for a in team}          # the last one that had begun
    entry = s | {"now": now, "agents": [
        b if b["job_id"] != s["job_id"] else b | {"attempt_id": a["id"], "role": a["role"], "state": a["state"], "patch": bool(a["patch_digest"])}
        for b in s["agents"] if b["job_id"] != s["job_id"] or (a := turn.get(b["id"]))]}
    if not over:
        unknown = {"state": "open", "outcome": None, "reason": None, "cancel_requested": False}
        then, entry = then | unknown | {"frozen_digest": None, "card": None}, entry | unknown | {"closed_at": None}
    return then, entry


def later(start: datetime, seconds: float) -> datetime:
    return start + timedelta(seconds=seconds)
