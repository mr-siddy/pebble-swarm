"""A swarm as lines of text, from GET /jobs/{id}/detail. Agents' words are not trusted: control characters,
which could move the cursor or change the terminal, never get through."""
from __future__ import annotations

from datetime import datetime

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text

from swarm.tui.theme import AMBER, DOT, GREEN, MUTED, RED, SPINNER, TEAL, UNDER, agent_colour

STEPS = 4               # of a working agent, unless everything is shown
DOING = {"read": ("Reading", "Read"), "edit": ("Editing", "Edited"), "search": ("Searching for", "Searched for"),
         "run": ("Running", "Ran"), "test": ("Testing with", "Tested with"), "other": ("Using", "Used")}
PROGRAMS = {"claude": "Claude Code", "codex": "Codex"}
KEPT = ("accepted", "inconclusive")
FAILED = {"no_candidate": "No usable result came of it", "rejected": "The result failed the checks",
          "cancelled": "Stopped", "baseline_failed": "The project could not be prepared"}


def clean(text: object, limit: int = 20_000) -> str:
    return "".join(c for c in str(text or "")[:limit] if c.isprintable() or c in "\n\t")


def took(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60:02d}m"


def when(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso) if iso else None


def agents(d: dict) -> list[dict]:
    return [a for a in d.get("attempts", []) if a["kind"] == "explore"]


def title(name: object, limit: int = 60) -> str:
    """A swarm's name is a folder's: invoice-rounding."""
    text = clean(name, 200).replace("-", " ").strip() or "swarm"
    return (text[:1].upper() + text[1:])[:limit]


def standing(j: dict) -> tuple[str, str, str]:
    """How a swarm is doing, from GET /world or its detail: a mark, a colour and words."""
    if j.get("state") != "closed":
        return "●", GREEN, "stopping" if j.get("cancel_requested") else "working"
    if j.get("reason") == "answered":
        return "✓", TEAL, "answered"
    return {"accepted": ("✓", TEAL, "done"), "inconclusive": ("!", AMBER, "done, some tests fail"),
            "cancelled": ("■", MUTED, "stopped")}.get(j.get("outcome") or "", ("✗", RED, "no result"))


def built_on(d: dict, a: dict) -> dict | None:
    """The agent whose patch this one started from."""
    digest = a.get("parent_digest")
    return next((b for b in agents(d) if digest and b is not a and b["patch_digest"] == digest), None)


def verdict(d: dict, a: dict) -> tuple[str, str]:
    """What became of an agent, in words and a colour."""
    if a["state"] == "running":
        return "working", GREEN
    if a["state"] == "lost":
        return "stopped", RED
    if not a["patch_digest"]:
        return "finished, no changes", MUTED
    checks = [e["verdict"] for e in d.get("evidence", []) if e["stage"] == "screen" and e["digest"] == a["patch_digest"]]
    if not checks:
        return "its changes are not checked yet", AMBER
    return ("its changes passed", TEAL) if checks[-1] == "pass" else ("its changes did not pass", RED)


def program(d: dict, a: dict) -> str:
    kind = next((s["agent"] for s in d.get("sources", []) if s["name"] == a["source"]), "")
    return PROGRAMS.get(kind, clean(kind, 40))


def lasted(d: dict, a: dict) -> str:
    start, end = when(a["started_at"]), when(a["ended_at"]) or when(d.get("now"))
    return took((end - start).total_seconds()) if start and end else ""


def result_digest(d: dict) -> str | None:
    """The patch the user can take: the final one, if it was kept."""
    kept = d.get("state") == "closed" and d.get("outcome") in KEPT and d.get("reason") != "answered"
    return d.get("frozen_digest") if kept else None


def _under(text: Text) -> Text:
    return Text.assemble(("  " + UNDER + " ", MUTED), text)


def step(s: dict) -> Text:
    said, detail = clean(s["text"], 400).replace("\n", " "), clean(s.get("detail"), 200)
    if s["kind"] == "say":
        return Text(said)
    now, done = DOING.get(s["kind"], DOING["other"])
    out = Text.assemble((now if s["ok"] is None else done, AMBER if s["ok"] is None else MUTED), " ", said)
    if detail:
        out.append(f"  {detail}", RED if s["ok"] is False else GREEN)
    elif s["ok"] is False:
        out.append("  failed", RED)
    return out


def _agent(a: dict, nth: int, programs: dict[str, str], now: datetime, tick: int, everything: bool) -> list[Text]:
    working, lost = a["state"] == "running", a["state"] == "lost"
    colour, steps = agent_colour(nth), a.get("steps") or []
    start, end = when(a["started_at"]), when(a["ended_at"])
    what = [programs.get(a["source"] or "", ""), clean(a["source"], 60), "planning" if a["role"] == "plan" else ""]
    if start:
        what.append(took(((end or now) - start).total_seconds()))
    head = Text.assemble((SPINNER[tick % len(SPINNER)] if working else DOT, colour), " ",
                         (clean(a.get("name") or "Agent", 40), f"bold {colour}"),
                         ("  " + " · ".join(x for x in what if x), MUTED))
    if lost:
        head.append("  stopped", RED)
    out = [head]
    if everything or working:
        shown = steps if everything else steps[-STEPS:]
        if len(steps) > len(shown):
            out.append(_under(Text(f"{len(steps) - len(shown)} earlier steps (ctrl+o shows all)", MUTED)))
        out += [_under(step(s)) for s in shown]
        if working and not steps:
            out.append(_under(Text("Starting", MUTED)))
    else:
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
    """The words of the agent whose result counts, else of the last one that finished."""
    done = [a for a in agents(d) if a["role"] == "work" and a["state"] == "succeeded"]
    best = [a for a in done if a["patch_digest"] and a["patch_digest"] == d.get("frozen_digest")] or done
    return clean(best[-1]["summary"]) if best else ""


def swarm(d: dict, *, tick: int = 0, everything: bool = False,
          files: list[tuple[str, int, int]] | None = None, applied: bool = False) -> Group:
    """One message's swarm, from its first agent to its result."""
    now, closed = when(d.get("now")) or datetime.now().astimezone(), d.get("state") == "closed"
    programs = {s["name"]: PROGRAMS.get(s["agent"], s["agent"]) for s in d.get("sources", [])}
    team, out = agents(d), []
    for i, a in enumerate(team):
        out += _agent(a, i, programs, now, tick, everything)
    if not closed:
        blocked = [clean(s["name"], 60) for s in d.get("sources", []) if s.get("blocked")]
        running = [a for a in team if a["state"] == "running"]
        if d.get("cancel_requested"):
            out.append(Text("Stopping…", AMBER))
        elif not team:
            out.append(Text(f"{SPINNER[tick % len(SPINNER)]} Getting the swarm ready", MUTED))
        elif not running:
            out.append(Text(f"{SPINNER[tick % len(SPINNER)]} Checking the result", MUTED))
        if blocked:
            out.append(Text(f"Waiting for {', '.join(blocked)}: its limit is reached or it needs a new sign-in", AMBER))
        return Group(*out)

    start = when(d.get("created_at"))
    ends = [t for a in d.get("attempts", []) if (t := when(a["ended_at"]))]
    facts = [f"{len(team)} agent{'s' * (len(team) != 1)}", took((max(ends) - start).total_seconds()) if ends and start else "", _cost(d)]
    tail = (" · ".join(x for x in facts if x), MUTED)
    if said := answer(d):
        out += [Text(""), Markdown(said, hyperlinks=False), Text("")]
    if d.get("reason") == "answered":
        out.append(Text.assemble((DOT, GREEN), " Answered, no files changed  ", tail))
    elif d.get("outcome") in KEPT:
        ok = d["outcome"] == "accepted"
        tested = any(e["stage"] == "screen" and e["digest"] == d.get("frozen_digest") and (e["stages"].get("visible") or {}).get("tested") for e in d.get("evidence", []))
        words = ("Done, tests pass" if tested else "Done, but there were no tests to run") if ok else "Done, but some tests fail"
        out.append(Text.assemble((DOT, GREEN if ok and tested else AMBER), f" {words}  ", tail))
        for name, plus, minus in files or []:
            out.append(_under(Text.assemble(clean(name, 300), (f"  +{plus}", GREEN), (f" −{minus}", RED))))
        if files:
            out.append(Text("  Applied to your folder" if applied else "  /diff shows the changes · /apply puts them in your folder",
                            GREEN if applied else MUTED))
    else:
        reason = clean(d.get("reason"), 200).replace("_", " ")
        words = FAILED.get(d.get("outcome") or "", "It did not finish")
        out.append(Text.assemble((DOT, MUTED if d.get("outcome") == "cancelled" else RED), f" {words}",
                                 f" ({reason})" if reason and d.get("outcome") != "cancelled" else "", "  ", tail))
    return Group(*out)
