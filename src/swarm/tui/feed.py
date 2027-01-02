"""A swarm as lines of text, from GET /jobs/{id}/detail. Agents' words are not trusted: control characters,
which could move the cursor or change the terminal, never get through."""
from __future__ import annotations

from collections import Counter
from datetime import datetime

from rich.console import Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

from swarm.names import HELPERS, NAMES, ORCHESTRATOR
from swarm.tui.theme import AMBER, DOT, GREEN, LINE, MUTED, RED, SAND, SPINNER, TEAL, UNDER, agent_colour

STEPS = 4               # of a working agent, unless everything is shown
DOING = {"read": ("Reading", "Read"), "edit": ("Editing", "Edited"), "search": ("Searching for", "Searched for"),
         "run": ("Running", "Ran"), "test": ("Testing with", "Tested with"), "other": ("Using", "Used")}
PROGRAMS = {"claude": "Claude Code", "codex": "Codex"}
KEPT = ("accepted", "inconclusive")
FAILED = {"no_candidate": "No usable result came of it", "rejected": "The result failed the checks",
          "cancelled": "Stopped", "baseline_failed": "The project could not be prepared"}


# why an agent did not get to its end: words, and whether something went wrong
ENDS = {"superseded": ("not needed: another result was ready", False), "cancelled": ("stopped with the swarm", False),
        "settle": ("stopped with the swarm", False), "usage_limit": ("its login reached its limit", True),
        "login_expired": ("its login needs a new sign-in: /login", True), "session_error": ("its container failed", True),
        "model_refused": ("its login may not use this model: /model", True),
        "model_unavailable": ("its login may not use this model, so another one was taken", True),
        "stopped": ("stopped", False), "conversation_lost": ("started again: its conversation was gone", True),
        "recovered": ("lost when Pebble Swarm restarted", True), "untracked": ("lost when Pebble Swarm restarted", True)}


def clean(text: object, limit: int = 20_000) -> str:
    return "".join(c for c in str(text or "")[:limit] if c.isprintable() or c in "\n\t")


def with_files(files: list[dict]) -> tuple:
    """What the person added to a message."""
    return ((f"\n  {UNDER} with " + clean(", ".join(f["label"] for f in files), 1_000), MUTED),) if files else ()


def took(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60:02d}m"


def when(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso) if iso else None


def agents(d: dict) -> list[dict]:
    return [a for a in d.get("attempts", []) if a["kind"] in ("explore", "merge")]


TALK = ("say", "handover")          # messages from one agent to another
NO_WORK = ("route", "reply")        # turns that are not work of a round
# turns that are no agent's (swarm.names.HELPERS): what they do, and what they did
HELPS = {"proof": ("writes hidden tests", "worked on the hidden tests"), "check": ("checks the result", "checked the result"),
         "merge": ("puts the parts together", "")}


def counted(team: list[dict]) -> list[dict]:
    """The agents of the team that work, without the orchestrator."""
    return [a for a in team if a["role"] != "route" and a["role"] not in HELPERS]


def since(s: dict, details: dict[str, dict]) -> list[str]:
    """The newest round of a swarm that gave work to any agent, and those after it. An agent that worked and then answered
    another one is told by GET /world with its answer, so its work is looked for in the details, too."""
    jobs = {a["job_id"] for a in s["agents"] if a["role"] not in NO_WORK}
    rounds = [r["job_id"] for r in s["rounds"]]
    at = next((i for i in reversed(range(len(rounds))) if rounds[i] in jobs or any(
        a["role"] not in NO_WORK for a in agents(details.get(rounds[i]) or {}))), len(rounds) - 1)
    return rounds[max(at, 0):]


def focus(s: dict, details: dict[str, dict] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """The agents of a swarm of GET /world in three parts. Those of now, its orchestrator first, then as they began: at work, or
    in the newest round that gave work to any agent. Those that only have their say there, the last one to join in last:
    earlier ones who were asked, answered or handed over. And the earlier ones, the last that worked first."""
    details = details or {}
    boss = next((a for a in reversed(s["agents"]) if a["role"] == "route"), None)       # after /new there is another one
    jobs, nth, talk = since(s, details), {}, {}
    for job in jobs:
        d = details.get(job) or {}
        who = {a["id"]: a.get("agent_id") or a["id"] for a in agents(d)}
        for a in agents(d):
            if job == jobs[0] and a["role"] not in NO_WORK:
                nth.setdefault(who[a["id"]], len(nth))
        for m in d.get("messages", []):
            for i in (m["from"], m["to"]) if m["kind"] in TALK else ():
                talk.setdefault(who.get(i, i), len(talk))
    now = [a for a in s["agents"] if a is boss or a["id"] in nth or a["role"] != "reply" and a["state"] == "running"
           or a["role"] not in NO_WORK and a["job_id"] == jobs[0]]
    beside = [a for a in s["agents"] if a not in now and a["role"] != "route" and (a["id"] in talk or a["role"] == "reply" and a["job_id"] in jobs)]
    old = [a for a in s["agents"] if a not in now and a not in beside]
    return (sorted(now, key=lambda a: (a is not boss, nth.get(a["id"], len(nth)))), sorted(beside, key=lambda a: talk.get(a["id"], len(talk))),
            sorted(old, key=lambda a: a["ended_at"] or "", reverse=True))


def talk(s: dict, details: dict[str, dict], d: dict | None) -> list[dict]:
    """What the agents said to each other in the newest round, oldest first. `d`: the swarm as `whole` tells it."""
    jobs = since(s, details)
    return [m for m in (d or {}).get("messages", []) if m["kind"] in TALK and m["id"].partition("/")[0] in jobs]


def tint(name: object) -> str:
    """An agent has the same colour everywhere; it goes with its name."""
    whole = str(name or "")
    name, _, again = whole.partition("-")
    if name == ORCHESTRATOR:
        return SAND
    if name in HELPERS.values():
        return MUTED
    if whole and (name not in NAMES or again and not again.isdecimal()):       # the person named it
        return agent_colour(sum(map(ord, whole.lower())))
    return agent_colour((NAMES.index(name) if name in NAMES else 0) + len(NAMES) * (int(again) - 1 if again.isdecimal() else 0))


def whole(s: dict, details: dict[str, dict]) -> dict | None:
    """A swarm of GET /world with all that is known of its agents: each one's latest turn, from the round that was in. It
    looks like GET /jobs/{id}/detail of the latest round, but the agents' ids are their own. None before that was read."""
    now = details.get(s["job_id"])
    if now is None or "attempts" not in now:
        return None
    who, called, team, evidence, said = {}, {}, [], [], []
    rounds = {r["job_id"]: d for r in s["rounds"] if (d := details.get(r["job_id"])) and "attempts" in d}
    known = list(rounds.values())
    for job, d in rounds.items():
        for a in agents(d):
            who[a["id"]] = a.get("agent_id") or a["id"]
        called |= {who[i]: name for i, name in names(d).items()}        # also those that are not in the team any more
        evidence += d.get("evidence", [])
        said += [m | {"id": f"{job}/{m['id']}", "from": who.get(m["from"], m["from"]), "to": who.get(m["to"], m["to"]),
                      "of": list(dict.fromkeys(who.get(i, i) for i in m["of"]))} for m in d.get("messages", [])]
    for b in s["agents"]:
        turn = next((a for d in known for a in agents(d) if a["id"] == b["attempt_id"]), None)
        if turn and turn["role"] == "reply":        # it worked in the same round: that is what to look at
            mine = [a for a in agents(rounds.get(b["job_id"], {})) if who[a["id"]] == b["id"] and a["role"] != "reply"]
            turn = mine[-1] | {"answers": turn["state"] == "running"} if mine else turn
        if turn:
            team.append(turn | {"id": b["id"], "job": b["job_id"], "turns": b.get("turns", 1)})
    return now | {"called": called, "attempts": team, "evidence": evidence, "messages": said, "sources": [x for d in reversed(known) for x in d.get("sources", [])]}


def title(name: object, limit: int = 60) -> str:
    """A swarm's name is a folder's: invoice-rounding."""
    text = clean(name, 200).replace("-", " ").strip() or "swarm"
    return (text[:1].upper() + text[1:])[:limit]


def project(s: dict) -> str:
    """What a swarm of GET /world is called: its folder's own name, or the task it is about."""
    return clean(s["name"], 60) or "swarm" if s.get("folder") else title(s["name"])


def standing(j: dict) -> tuple[str, str, str]:
    """How a swarm is doing, from GET /world or its detail: a mark, a colour and words."""
    if j.get("state") != "closed":
        return "●", GREEN, "stopping" if j.get("cancel_requested") else "working"
    if j.get("reason") == "answered":
        return "✓", TEAL, "answered"
    return {"accepted": ("✓", TEAL, "done"), "inconclusive": ("!", AMBER, "done, some tests fail"), "rejected": ("✗", RED, "failed its checks"),
            "cancelled": ("■", MUTED, "stopped")}.get(j.get("outcome") or "", ("✗", RED, "no result"))


def doing(s: dict) -> tuple[str, str, str]:
    """How a swarm of GET /world is doing: when no agent of it works, its result is being checked."""
    mark, colour, words = standing(s)
    idle = s["state"] != "closed" and s["agents"] and not any(a["state"] == "running" for a in s["agents"])
    return mark, colour, "checking the result" if idle else words


def ago(iso: str | None, now: str | None) -> str:
    then, today = when(iso), when(now) or datetime.now().astimezone()
    if then is None:
        return ""
    s = (today - then).total_seconds()
    return "just now" if s < 60 else f"{int(s // 60)}m ago" if s < 3600 else f"{int(s // 3600)}h ago" if s < 86400 else f"{int(s // 86400)}d ago"


def age(s: dict, now: str) -> str:
    """How long a swarm of GET /world has been working on its latest message, or how long ago it ended."""
    start, end = when(s["rounds"][-1]["created_at"] if s.get("rounds") else s["created_at"]), when(now)
    if s["state"] != "closed" and start and end:
        return took((end - start).total_seconds())
    return ago(s.get("closed_at") or s["created_at"], now)


def built_on(d: dict, a: dict) -> dict | None:
    """The agent whose patch this one started from."""
    digest = a.get("parent_digest")
    return next((b for b in agents(d) if digest and b is not a and b["patch_digest"] == digest), None)


def checks(d: dict, a: dict) -> dict | None:
    """The agent whose result this one looks over: a checker's, or a passing one, for only then does one start from it."""
    said = {e["digest"]: e["verdict"] for e in d.get("evidence", []) if e["stage"] == "screen"}         # the last word counts
    return built_on(d, a) if a["role"] == "check" or said.get(a.get("parent_digest")) == "pass" else None


def repairs(d: dict, a: dict) -> str:
    """Whose refused result this turn puts right."""
    by = built_on(d, a) if a["role"] == "work" and not checks(d, a) else None
    refused = by and any(e["stage"] == "screen" and e["digest"] == a["parent_digest"] and e["verdict"].startswith("rejected") for e in d.get("evidence", []))
    return "" if not refused else "repairs " + ("the joined" if by["role"] == "merge" else "its" if by.get("name") == a.get("name") else clean(by.get("name"), 40) + "'s") + " result"


def cut_short(d: dict, a: dict) -> tuple[str, str]:
    """Why an agent was stopped, in words and a colour."""
    words, wrong = ENDS.get(a.get("lost_reason") or a.get("ended_by") or "", ("stopped", d.get("outcome") != "cancelled"))
    return words, RED if wrong else MUTED


def busy(a: dict) -> bool:
    """Whether an agent works, or answers another one."""
    return a["state"] == "running" or bool(a.get("answers"))


def verdict(d: dict, a: dict) -> tuple[str, str]:
    """What became of an agent, in words and a colour."""
    if a.get("answers") or a["role"] == "reply" and a["state"] == "running":
        return "answers another agent", GREEN
    if a["role"] == "reply" and a["state"] == "succeeded":
        return "has answered", MUTED
    if a["state"] == "running":
        return HELPS.get(a["role"], ("working",))[0], GREEN
    if a["state"] == "lost":
        return cut_short(d, a)
    if a["role"] in ("proof", "check"):
        return HELPS[a["role"]][1], MUTED
    if not a["patch_digest"]:
        return ("broke off, no changes", AMBER) if a.get("cli_ok") is False else ("finished, no changes", MUTED)
    said = [e["verdict"] for e in d.get("evidence", []) if e["stage"] == "screen" and e["digest"] == a["patch_digest"]]
    if not said:
        return "its changes are not checked yet", AMBER
    return ("its changes passed", TEAL) if said[-1] == "pass" else ("its changes did not pass", RED)


def program(d: dict, a: dict) -> str:
    kind = next((s["agent"] for s in d.get("sources", []) if s["name"] == a["source"]), "")
    return PROGRAMS.get(kind, clean(kind, 40))


def many(n: int) -> str:
    """12, 3.4k, 56k, 1.2M."""
    for size, unit in ((1_000_000, "M"), (1_000, "k")):
        if n >= size:
            return f"{n / size:.1f}".removesuffix(".0") + unit if n < 10 * size else f"{n // size}{unit}"
    return str(n)


def memory(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n // 10**6} MB"


def gauge(part: float, width: int, colour: str) -> Text:
    full = min(width, max(round(part * width), part > 0))
    return Text.assemble(("━" * full, RED if part > 0.95 else AMBER if part > 0.8 else colour), ("─" * (width - full), LINE))


def stats(d: dict, a: dict, colour: str) -> list[Text]:
    """How an agent is doing: only what was reported, each on a line of its own."""
    v, running = a.get("vitals") or {}, a["state"] == "running"
    out: list[Text] = []

    def line(name: str, *parts) -> None:
        out.append(Text.assemble((f"{name:<9}", MUTED), *parts))

    told = a.get("told") or {}
    if model := v.get("model") or told.get("model"):
        by = {"you": "you chose it", "orchestrator": "the orchestrator chose it"}.get(told.get("by") or "", "")
        line("model", clean(model, 80), (f"  {clean(told['effort'], 20)} effort" if told.get("effort") else "", ""), (f"  {by}" if by else "", MUTED))
    if v.get("input") or v.get("output"):
        cached = f"  {many(v['cached'])} of them from cache" if v.get("cached") else ""
        line("tokens", f"{many(v.get('input', 0))} in · {many(v.get('output', 0))} out", (cached, MUTED))
    context, limit = v.get("context", 0), v.get("compact_at") or v.get("window") or 0
    if limit:
        line("context", many(context), (f", compacts at {many(limit)}  " if v.get("compact_at") else f" of {many(limit)}  ", MUTED),
             gauge(context / limit, 10, colour))
    elif context:
        line("context", many(context))
    if v.get("compacting") and running:
        line("", ("compacting now", AMBER))
    elif v.get("compactions"):
        line("", f"compacted {v['compactions']} time{'s' * (v['compactions'] != 1)}")
    if v.get("box"):
        line("terminal", clean(v["box"], 80), ("" if running else "  closed", MUTED))
    if v.get("memory_used") and v.get("memory") and running:
        line("memory", memory(v["memory_used"]), (f" of {memory(v['memory'])}", MUTED))
    steps = len(a.get("steps") or [])
    if steps or v.get("calls"):
        line("work", " · ".join(x for x in (f"{steps} step{'s' * (steps != 1)}" if steps else "",
                                             f"{v['calls']} answer{'s' * (v['calls'] != 1)} of the model" if v.get("calls") else "") if x))
    return out


def reason(d: dict, a: dict) -> str:
    """Why an agent's changes did not pass."""
    said = [m for m in d.get("messages", []) if m["kind"] == "check" and m["to"] == a["id"]]
    return clean(said[-1]["text"], 300) if said and said[-1]["good"] is False else ""


def names(d: dict) -> dict[str, tuple[str, str]]:
    """Each agent's name and colour."""
    return d.get("called", {}) | {a["id"]: (clean(a.get("name") or "Agent", 40), tint(a.get("name"))) for a in agents(d)}


def given(d: dict, a: dict) -> Text | None:
    """What an agent was given of the others' work: whose changes and whose notes."""
    who, task = names(d), next((m for m in d.get("messages", []) if m["kind"] == "task" and m["to"] == a["id"]), None)
    of = [who[i] for i in (task or {}).get("of", []) if i in who]
    if not of:
        return None
    out = Text("from ", MUTED)
    for i, (name, colour) in enumerate(of):
        out.append(", " if i else "", MUTED).append(name, f"bold {colour}")
    return out


def orchestrator(d: dict) -> str:
    """What the swarm itself is doing, between its agents."""
    team = agents(d)
    running = [a for a in team if a["state"] == "running"]
    seen = {e["digest"] for e in d.get("evidence", []) if e["stage"] == "screen"}
    waiting = [a for a in team if a["patch_digest"] and a["patch_digest"] not in seen and a.get("job", d.get("job_id")) == d.get("job_id")]
    if d.get("cancel_requested"):
        return "stopping"
    if d.get("state") in ("grading", "settling"):
        return "checking the result"
    if any(a["role"] == "route" for a in running):
        return "decides who does what"
    if waiting:
        return f"checking {clean(waiting[0].get('name'), 40)}'s changes"
    working = [a for a in running if a["role"] not in ("reply", "proof")]
    if any(a["role"] == "merge" for a in working):
        return "putting the parts together"
    if working and all(a["role"] == "check" for a in working):
        return "checking the result"
    if running and all(a["role"] == "proof" for a in running):
        return "waits for the proofs"
    running = [a for a in working if a["role"] != "check"] or [a for a in running if a["role"] == "reply"]
    if running:
        return f"waits for {clean(running[0].get('name'), 40)}" if len(running) == 1 else f"waits for {len(running)} agents"
    return "deciding what is next" if team else "getting ready"


SWARM = "Swarm"


def message(d: dict, m: dict, apart: bool = False) -> Text:
    """Who told whom what: 14:05  Flint → Swarm  changes and notes. `apart`: the words in full, below who says them."""
    who = names(d) | {None: (SWARM, SAND), "you": ("you", GREEN)}
    then = when(m["at"])
    (a, one), (b, two) = who.get(m["from"], ("Agent", MUTED)), who.get(m["to"], ("Agent", MUTED))
    out = Text.assemble((f"{then.astimezone():%H:%M}  " if then else "", MUTED), (a, f"bold {one}"), (" → ", MUTED), (b, f"bold {two}"), "\n" if apart else "  ")
    said = clean(m["text"]) if apart else clean(m["text"], 300).replace("\n", " ")
    if m["kind"] == "check":
        return out.append("your changes passed the check", TEAL) if m["good"] else out.append(f"your changes did not pass: {said}", RED)
    if m["kind"] == "lost":
        words, wrong = ENDS.get(said, ("stopped", False))
        return out.append(words, RED if wrong else MUTED)
    if m["kind"] == "answer":
        return out.append(said, TEAL)
    if m["kind"] == "handover":
        return out.append("handed over: ", MUTED).append(said)
    if m["kind"] == "result":
        _, colour, words = standing({"state": "closed", "outcome": m["text"]})
        of = [who[i][0] for i in m["of"] if i in who]
        return out.append(words + (f", with {of[0]}'s changes" if of else ""), colour)
    return out.append(said)


def lasted(d: dict, a: dict) -> str:
    start, end = when(a["started_at"]), when(a["ended_at"]) or when(d.get("now"))
    return took((end - start).total_seconds()) if start and end else ""


def card(d: dict) -> dict | None:
    """What the result does of what was asked (swarm.card); None if there is none."""
    if d.get("state") != "closed" or d.get("reason") == "answered":
        return None
    if "card" not in d and d.get("outcome") in KEPT and d.get("frozen_digest"):     # from a service that is older than this app
        return {"tag": "unproven" if d.get("reason") in ("pass", "inconclusive") else "ungraded", "changed": {"files": 0, "paths": []},
                "requirements": [], "assumed": [], "risks": [], "checks": [], "shots": [], "left_out": 0}
    return d.get("card")


def documents(d: dict) -> dict | None:
    """The design or plan that the orchestrator wrote, if the round has no other result (swarm.chats.documents_left)."""
    return d.get("documents") if d.get("state") == "closed" and not card(d) else None


def beside(d: dict) -> dict | None:
    """The same, if there is a result that is not good enough to go in by itself: then they go in without it."""
    return d.get("documents") if card(d) else None


def _wrote(paths: list[str]) -> str:
    more = f" and {len(paths) - NAMED} more" if len(paths) > NAMED else ""
    return f"Wrote {', '.join(clean(p, 120) for p in paths[:NAMED])}{more}"


def goes_in(d: dict) -> bool:
    """Whether the result goes into the folder by itself."""
    return documents(d) is not None or (card(d) or {}).get("tag") in ("proven", "unproven")


def in_base(d: dict) -> bool:
    """Whether later rounds start from this result, also if it is not in the folder (swarm.chats._keep_last)."""
    return documents(d) is not None or d.get("outcome") in KEPT and (card(d) or {"tag": "failed"})["tag"] != "failed"


def result_digest(d: dict) -> str | None:
    """The patch the person can take: the final one, also if it failed."""
    return d.get("frozen_digest") if card(d) else (documents(d) or {}).get("digest")


def _under(text: Text) -> Text:
    return Text.assemble(("  " + UNDER + " ", MUTED), text)


def step(s: dict) -> Text:
    said, detail = clean(s["text"], 400).replace("\n", " "), clean(s.get("detail"), 200)
    if s["kind"] == "say":
        return Text(said)
    now, done = DOING.get(s["kind"], DOING["other"])
    out = Text.assemble((now if s["ok"] is None else done, AMBER if s["ok"] is None else MUTED), " ", said)
    if detail:
        out.append(f"  {detail}", MUTED if detail == "interrupted" else RED if s["ok"] is False else GREEN)
    elif s["ok"] is False:
        out.append("  failed", RED)
    return out


def _agent(d: dict, a: dict, programs: dict[str, str], now: datetime, tick: int, everything: bool) -> list[Text]:
    working, lost, route = a["state"] == "running", a["state"] == "lost", a["role"] == "route"
    colour, steps = tint(a.get("name")), a.get("steps") or []
    start, end = when(a["started_at"]), when(a["ended_at"])
    by, helper = checks(d, a), a["role"] in HELPERS
    what = [programs.get(a["source"] or "", ""), clean(a["source"], 60), "planning" if a["role"] == "plan" else "decides who does what" if route and working else "",
            "answers another agent" if a["role"] == "reply" and working else "answered another agent" if a["role"] == "reply" else "",
            f"{'checked' if helper and not working else 'checks'} {'the joined' if by['role'] == 'merge' else clean(by.get('name'), 40) + "'s"} result" if by else HELPS[a["role"]][not working] if helper else repairs(d, a)]
    if start:
        what.append(took(((end or now) - start).total_seconds()))
    head = Text.assemble((SPINNER[tick % len(SPINNER)] if working else DOT, colour), " ",
                         (clean(a.get("name") or "Agent", 40), f"bold {colour}"),
                         ("  " + " · ".join(x for x in what if x), MUTED))
    if lost:
        words, tone = cut_short(d, a)
        head.append(f"  {words}", tone)
    out = [head]
    if everything or working:
        shown = steps if everything else steps[-STEPS:]
        if len(steps) > len(shown):
            out.append(_under(Text(f"{(n := len(steps) - len(shown))} earlier step{'s' * (n != 1)} (ctrl+o shows all)", MUTED)))
        out += [_under(step(s)) for s in shown]
        if working and not steps and a["role"] != "merge":
            out.append(_under(Text("Starting", MUTED)))
    elif route:             # what it told the person; if that is the whole answer, it comes in full below
        if d.get("reason") != "answered" and (said := " ".join(clean(a.get("summary"), 600).split())):
            out.append(_under(Text(said)))
    elif a["role"] == "reply":
        if said := " ".join(clean(a.get("summary"), 600).split()):
            out.append(_under(Text(said)))
    elif not helper:        # what those found is on the card
        edited = len({s["text"] for s in steps if s["kind"] == "edit"})
        tests = [s for s in steps if s["kind"] == "test"]
        parts = [f"{len(steps)} step{'s' * (len(steps) != 1)}"] + ([f"edited {edited} file{'s' * (edited != 1)}"] if edited else [])
        line = Text(", ".join(parts), MUTED)
        if tests and tests[-1].get("detail"):
            line.append("  " + clean(tests[-1]["detail"], 160), RED if tests[-1]["ok"] is False else GREEN)
        out.append(_under(line))
    if a.get("error") and not working:
        out.append(_under(Text(clean(a["error"], 300), RED)))
    return out


def _usd(micros: int) -> str:
    cents = -(-int(micros) // 10_000)       # rounded up
    return f"${cents // 100}.{cents % 100:02d}"


def _cost(d: dict) -> str:
    if d.get("charged_micros"):
        return f"{_usd(d['charged_micros'])} charged"
    return f"about {_usd(d['shadow_micros'])} of plan use, not charged" if d.get("shadow_micros") else ""


def answer(d: dict) -> str:
    """The words of the agent whose result counts, else of the last one that finished, else of the orchestrator."""
    ended = [a for a in agents(d) if a["state"] == "succeeded"]
    done = [a for a in ended if a["role"] == "work"] or [a for a in ended if a["role"] == "route" and d.get("reason") == "answered"]
    best = [a for a in done if a["patch_digest"] and a["patch_digest"] == d.get("frozen_digest")]
    if not best and any(a["role"] == "merge" and a["patch_digest"] == d.get("frozen_digest") for a in ended):      # code put it together: each has its say
        last = {a.get("name"): clean(a["summary"]).strip() for a in done if a["patch_digest"]}
        return "\n\n".join(f"**{clean(name, 40)}:** {said}" for name, said in last.items() if said)
    return clean((best or done)[-1]["summary"]) if done else ""


def fate(state: str, to: str, facts: dict) -> Text:
    """What becomes of a message that started no round."""
    if state == "failed":
        return _under(Text(clean(facts.get("failed"), 500), RED))
    words, colour = {"telling": (f"{to} gets this in a moment", AMBER), "told": (f"{to} was told", TEAL), "dropped": ("Taken back", MUTED),
                     "waiting": ("Waits until the swarm is done with what it does now", MUTED)}.get(state, ("Starting", MUTED))
    return _under(Text(words, colour))


def swarm(d: dict, *, tick: int = 0, everything: bool = False,
          files: list[tuple[str, int, int]] | None = None, applied: bool = False, problem: str = "",
          facts: dict | None = None, folder: bool = True, newest: bool = True, wrote_in: bool = False) -> Group:
    """What came of one message, from the orchestrator to the result. `facts`: what the swarm noticed before it began.
    `folder`: the conversation has one. `newest`: its result is the last one, which /diff and /apply are about.
    `wrote_in`: the design or plan is in the folder, though the result is not."""
    now, closed = when(d.get("now")) or datetime.now().astimezone(), d.get("state") == "closed"
    programs = {s["name"]: PROGRAMS.get(s["agent"], s["agent"]) for s in d.get("sources", [])}
    team, out = agents(d), []
    if changed := (facts or {}).get("changed"):
        out.append(_under(Text("You changed " + ", ".join(clean(c, 80) for c in changed[:3]) + (f" and {len(changed) - 3} more" if len(changed) > 3 else ""), MUTED)))
    if (facts or {}).get("set_aside"):
        out.append(_under(Text("Earlier results did not fit to that, so the swarm goes on with your files as they are", AMBER)))
    for a in team:
        out += _agent(d, a, programs, now, tick, everything)
    if not closed:
        blocked = [clean(s["name"], 60) for s in d.get("sources", []) if s.get("blocked")]
        running = [a for a in team if a["state"] == "running"]
        if d.get("cancel_requested"):
            out.append(Text("Stopping…", AMBER))
        elif not team:
            out.append(Text(f"{SPINNER[tick % len(SPINNER)]} Getting the swarm ready", MUTED))
        elif not running:
            decided = all(a["role"] in NO_WORK for a in team)
            out.append(Text(f"{SPINNER[tick % len(SPINNER)]} {'Getting the agents ready' if decided else 'Checking the result'}", MUTED))
        if blocked:
            out.append(Text(f"Waiting for {', '.join(blocked)}: its limit is reached or it needs a new sign-in", AMBER))
        return Group(*out)

    start = when(d.get("created_at"))
    ends = [t for a in d.get("attempts", []) if (t := when(a["ended_at"]))]
    n = len({a.get("name") for a in counted(team) if a["role"] != "reply"})
    facts = [f"{n} agent{'s' * (n != 1)}" if n else "", took((max(ends) - start).total_seconds()) if ends and start else "", _cost(d)]
    tail = (" · ".join(x for x in facts if x), MUTED)
    if said := answer(d):
        out += [Text(""), Markdown(said, hyperlinks=False), Text("")]
    if wrote := documents(d):
        built = "" if d.get("reason") == "answered" else f"{FAILED.get(d.get('outcome') or '', FAILED['no_candidate'])}. "
        out.append(Text.assemble((DOT, GREEN if not built else RED), f" {built}{_wrote(wrote['paths'])}  ", tail))
        out.append(Text("  ").append_text(_where({"tag": "document", "requirements": []}, applied, problem, folder, newest)))
    elif d.get("reason") == "answered":
        out.append(Text.assemble((DOT, GREEN), " Answered, no files changed  ", tail))
    elif found := card(d):
        out += _card(d, found, tail, files or [], applied, problem, everything, folder, newest)
        if plan := beside(d):
            out.append(Text.assemble(("  ", ""), _wrote(plan["paths"]), (" · in your folder, without the rest" if wrote_in else " · /apply puts it in your folder" if folder else "", MUTED)))
    elif d.get("reason") == "model_refused":
        a = next((a for a in team if "model_refused" in (a.get("lost_reason"), a.get("ended_by"))), {})
        out.append(Text.assemble((DOT, RED), f" The login {clean(a.get('source'), 60)} may not use {clean((a.get('told') or {}).get('model') or 'this model', 100)}. "
                                 "Choose another one with /model, then send your message again.  ", tail))
    else:
        reason = clean(d.get("reason"), 200).replace("_", " ")
        words = FAILED.get(d.get("outcome") or "", "It did not finish")
        out.append(Text.assemble((DOT, MUTED if d.get("outcome") == "cancelled" else RED), f" {words}",
                                 f" ({reason})" if reason and d.get("outcome") != "cancelled" else "", "  ", tail))
    return Group(*out)


# ---------------------------------------------------------------- the decision card

TAGS = {"proven": ("Proven", GREEN), "unproven": ("Unproven", AMBER), "failed": ("Failed", RED), "ungraded": ("Not checked to the end", AMBER)}
ITEM = 160              # characters of one thing on the card
NAMED = 3               # files that are named; more are counted


def _item(text: object) -> str:
    said = " ".join(clean(text, ITEM + 1).split())
    return said if len(said) <= ITEM else said[:ITEM].rstrip() + "…"


def _wanted(r: dict, shots: set[int], many: bool) -> Text:
    """One thing that was asked for, and what is known of it."""
    out = Text.assemble((f"{r['n']}  ", MUTED) if many else "", _item(r["words"]))
    why = "see the screenshot: /shots" if r["n"] in shots and r["state"] == "unproven" else _item(r["why"])
    if r["state"] == "failed" and not why and r["expect"]:
        why = f"expected: {_item(r['expect'])}"
    if r["state"] == "proven" and r["proof"] == "keeps":
        why = "still as before"
    return out.append(f" ({why})", MUTED if r["state"] != "failed" else RED) if why else out


def _places(paths: list[str]) -> str:
    """The folders where most of the changes are, two levels deep."""
    found = [p for p, _ in Counter("/".join(p.split("/")[:-1][:2]) for p in paths).most_common()]
    named = [clean(p, 60) or "the top folder" for p in found[:2]]
    rest = len(found) - len(named)
    return " and ".join(named) if not rest else f"{', '.join(named)} and {rest} more"


def _changed(c: dict, files: list[tuple[str, int, int]], everything: bool) -> Text:
    def lines(plus: int, minus: int) -> tuple:
        return (f" +{plus}", GREEN), (f" −{minus}", RED)
    out, paths = Text(), [f[0] for f in files] or c["changed"]["paths"]
    n = len(files) or c["changed"]["files"]
    if files and (everything or n <= NAMED):
        for i, (name, plus, minus) in enumerate(files):
            out.append(("\n" if everything else ", ") if i else "").append_text(Text.assemble(clean(name, 300), *lines(plus, minus)))
    elif n:
        out.append(f"{n} file{'s' * (n != 1)}" + (f" in {_places(paths)}" if paths else ""))
        if files:
            out.append_text(Text.assemble(*lines(sum(f[1] for f in files), sum(f[2] for f in files))))
    if left := c["left_out"]:
        out.append(f"{' · ' if n else ''}{left:,} ignored file{'s' * (left != 1)} left out", MUTED)
    return out


def _headline(d: dict, c: dict) -> tuple[str, str]:
    """The tag; of a round of before there were requirements, what is known of its tests."""
    (words, colour), asked = TAGS[c["tag"]], c["requirements"]
    n = sum(r["state"] == c["tag"] for r in asked)
    if c["tag"] == "unproven" and asked and not n:
        return "Proven, but some tests still fail", AMBER
    if c["tag"] != "proven" and 0 < n and len(asked) > 1:
        return f"{n} of {len(asked)} {c['tag']}", colour
    if d.get("outcome") == "cancelled":
        return "Stopped", MUTED
    if asked or c["tag"] in ("failed", "ungraded"):
        reason = clean(d.get("reason"), 200).replace("_", " ")
        return words + (f" ({reason})" if c["tag"] == "ungraded" and reason else ""), colour
    if d.get("outcome") != "accepted":
        return "Done, but some tests fail", AMBER
    tested = any(e["stage"] == "screen" and e["digest"] == d.get("frozen_digest") and (e["stages"].get("visible") or {}).get("tested") for e in d.get("evidence", []))
    return ("Done, tests pass", GREEN) if tested else ("Done, but there were no tests to run", AMBER)


def _where(c: dict, applied: bool, problem: str, folder: bool, newest: bool) -> Text:
    """Whether the result is in the person's folder, why not, and what they can do."""
    n, look = sum(r["state"] == "unproven" for r in c["requirements"]), " · /diff shows the changes" if newest else ""
    if applied:
        but = ", although it failed" if c["tag"] == "failed" else f", {n} thing{'s' * (n != 1)} unproven" if n else ", some tests still fail" if c["tag"] == "unproven" and c["requirements"] else ""
        return Text.assemble(("In your folder", f"bold {GREEN}"), (f"{but}", AMBER), (f"{look} · /undo takes it out", MUTED))
    if not folder:
        return Text.assemble("This conversation has no folder", (f"{look} · /web lets you download the project", MUTED))
    why = {"failed": ", because it failed", "ungraded": ", because it was not checked to the end"}.get(c["tag"], " yet")
    take = {"failed": "puts it in anyway", "ungraded": "puts it in anyway"}.get(c["tag"], "puts it there")
    return Text.assemble(("Not in your folder", f"bold {RED if problem or c['tag'] == 'failed' else AMBER}"), f": {problem}" if problem else why,
                         (f"{look} · /apply {take}" if newest else "", MUTED))


def _card(d: dict, c: dict, tail: tuple, files: list[tuple[str, int, int]], applied: bool, problem: str, everything: bool, folder: bool, newest: bool) -> list:
    asked, shots, (words, colour) = c["requirements"], {x["n"] for x in c["shots"]}, _headline(d, c)
    rows = Table.grid(padding=(0, 2, 0, 0))
    rows.add_column(width=10, no_wrap=True)
    rows.add_column(ratio=1)

    def row(name: str, *lines: Text, colour: str = MUTED) -> None:
        if lines and any(lines):
            rows.add_row(Text(f"  {name}", colour), Text("\n").join(lines))
    row("Changed", _changed(c, files, everything))
    if asked:
        by = {state: [_wanted(r, shots, len(asked) > 1) for r in asked if r["state"] == state] for state in ("failed", "proven", "unproven")}
        assumed = [Text(_item(x)) for x in c["assumed"]]
        row("Failed", *by["failed"], colour=RED)
        row("Proven", *by["proven"], colour=GREEN)
        nothing = Text("nothing", MUTED)
        if by["unproven"] or assumed:
            row("Unproven", *(by["unproven"] or [nothing]), colour=AMBER if by["unproven"] else MUTED)
            row("Assumed", *(assumed or [nothing]))
        else:
            row("Unproven", Text("nothing · Assumed: nothing", MUTED))
    row("Risk", *(Text.assemble(_item(x), ("" if n < c.get("known", 0) else " (the checker thinks so, no test shows it)", MUTED)) for n, x in enumerate(c["risks"])), colour=AMBER if c["risks"] else MUTED)
    if c["checks"] and (asked or any(x["ok"] is False for x in c["checks"])):
        said = [Text(f"{clean(x['name'], 80)}: {_item(x['text'])}", {True: "", False: RED, None: MUTED}[x["ok"]]) for x in c["checks"]]
        row("Checks", Text(" · ", MUTED).join(said))
    head = Table.grid(padding=(0, 1, 0, 0))
    head.add_row(Text(DOT, colour), Text.assemble((words, f"bold {colour}"), "  ", tail))
    return [head, rows, Padding(_where(c, applied, problem, folder, newest), (0, 0, 0, 2))]
