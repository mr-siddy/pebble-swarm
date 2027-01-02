"""The orchestrator's plan: what it can say, how that is read, and what code finds wrong with it. Pure.

`read` takes what it can and leaves the rest out; a plan of version 0.1, which has only tasks, is one too. `problems` says
what cannot be carried out, in words for the orchestrator."""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, replace

from swarm import areas, crew
from swarm.crew import Kind, Want
from swarm.views import AgentView

MAX_TASK = 20_000
WHY_CHARS = 300
MAX_QUESTIONS, QUESTION_CHARS = 3, 500
WORDS_CHARS, SPEC_CHARS, PATTERN_CHARS = 2_000, 4_000, 200
MAX_PATTERNS = 50                       # of one part
MAX_NUMBER = 999                        # of a requirement

PROOFS = ("test", "keeps", "look")      # new behaviour; must stay as it is; only the person can tell


@dataclass(frozen=True)
class Requirement:
    """One thing the person asked for."""
    id: int
    words: str                          # their own
    proof: str = "look"                 # one of PROOFS
    expect: str = ""                    # what can be seen when it is met: all that a builder hears of a failed proof


@dataclass(frozen=True)
class Interface:
    """What two or more parts agree on."""
    name: str
    between: tuple[str, ...]            # labels of parts
    spec: str


@dataclass(frozen=True)
class Part:
    task: str
    agent: AgentView | None = None      # None: a new one
    direct: bool = False                # the person's own words, not the orchestrator's
    want: Want = Want()
    given: tuple[AgentView, ...] = ()   # those whose earlier work it takes over
    why: str = ""                       # of a new one: why nobody who is there
    name: str = ""                      # of the agent, also of one that has not started (`_named`)
    nth: int | None = None              # its number, if it is new
    area: tuple[str, ...] = ()          # file patterns that are its own in this round
    requirements: tuple[int, ...] = ()  # ids of what it has to meet
    after: tuple[int, ...] = ()         # parts (their place in the plan) that must have passed before it starts
    label: str = ""                     # what the plan calls this part, for `after` and `between`; else its agent's name, or its place from 1 on
    fresh: bool = False                 # its agent starts a new conversation, with what it left itself


@dataclass(frozen=True)
class Plan:
    do: str                             # answer | ask | work | compete
    parts: tuple[Part, ...] = ()        # to compete: the same task for each
    check: bool = False
    checker: Want = Want()
    requirements: tuple[Requirement, ...] = ()
    interfaces: tuple[Interface, ...] = ()
    assumed: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()     # to ask: the round ends with them
    design: bool = False                # to ask: while a design or a plan is worked out, so more questions may follow
    start: str = ""                     # how the project is started, if the orchestrator says so: a command ...
    url: str = ""                       # ... and the address where it answers
    unknown: tuple[tuple[str, str], ...] = ()      # (who, whom): what it names as a part and is none
    strangers: tuple[str, ...] = ()     # with a crew: names it gives work to that nobody in it has


# ---------------------------------------------------------------- reading the plan

_BLOCK = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*(\w*)[^\n]*\n(.*?)^[ \t]*\1[ \t]*$", re.M | re.S)


def _found(said: str) -> tuple[dict, int, int] | None:
    """The last block that is a plan, and where it is."""
    for m in reversed(list(_BLOCK.finditer(said))):
        if m[2].lower() in ("swarm", "json", ""):
            try:
                plan = json.loads(m[3])
            except ValueError:
                continue
            if isinstance(plan, dict) and "do" in plan:
                return plan, m.start(), m.end()
    return None


def _beside(said: str, found: tuple[dict, int, int]) -> str:
    return (said[:found[1]] + said[found[2]:]).strip()


def without_plan(said: str) -> str:
    """What the orchestrator said, for people, with its questions."""
    found = _found(said)
    if found is None:
        return said
    words = _beside(said, found)
    new = [q for q in questions(said) if _letters(q) not in _letters(words)]
    asked = new if len(new) < 2 else [f"{n}. {q}" for n, q in enumerate(new, 1)]
    return "\n\n".join(x for x in (words, "\n".join(asked)) if x)


def questions(said: str) -> tuple[str, ...]:
    """What the person was asked, if that is how it ended."""
    plan = read(said, ())
    return plan.questions if plan and plan.do == "ask" else ()


def designs(said: str) -> bool:
    """Whether it asked that to work out a design or a plan."""
    plan = read(said, ())
    return plan is not None and plan.design


def read(said: str, agents: tuple[AgentView, ...], kinds: tuple[Kind, ...] = (), crew_only: bool = False) -> Plan | None:
    """The plan in the orchestrator's final message; None if there is none that can be followed. `crew_only`: `agents` are all there are.
    Each can have several parts, one after the other, and what it is was decided by the person."""
    found = _found(said)
    if found is None:
        return None
    plan = found[0]
    if plan["do"] == "answer":
        return Plan("answer") if _beside(said, found) else None
    if plan["do"] == "ask":
        asked = tuple(q for x in _list(plan.get("questions")) if (q := _line(x, QUESTION_CHARS)))[:MAX_QUESTIONS]
        return Plan("ask", questions=asked, design=plan.get("design") is True) if asked else None
    wishes, given = _wishes(plan.get("requirements")), plan.get("agents")
    ids = tuple(r.id for r in wishes)
    start = plan.get("start") if isinstance(plan.get("start"), dict) else {"command": plan.get("start")}
    more = {"requirements": wishes, "assumed": tuple(x for a in _list(plan.get("assumed")) if (x := _line(a, WORDS_CHARS))),
            "start": _line(start.get("command"), WORDS_CHARS), "url": _line(start.get("url"), WORDS_CHARS)}
    if plan["do"] == "compete":
        task = _task(plan.get("task"))
        wants = [crew.asked(g, kinds) for g in given if isinstance(g, dict)] if isinstance(given, list) else []
        parts = tuple(Part(task, want=w, requirements=ids, label=str(n)) for n, w in enumerate([*wants, Want(), Want()][:max(2, len(wants))], 1))
        return Plan("compete", parts, **more, **_agreed(plan, parts)) if task else None
    if plan["do"] != "work" or not isinstance(given, list) or not given:
        return None
    known, parts, strangers = {a.name.lower(): a for a in agents}, [], []
    for n, g in enumerate(given, 1):
        task = _task(g.get("task")) if isinstance(g, dict) else ""
        if not task:
            return None
        name = str(g.get("name", "")).strip()
        agent = known.get(name.lower()) if crew_only else known.pop(name.lower(), None)     # one agent, one task
        if crew_only and agent is None:
            strangers.append(_line(name, 80) or "new")
        again = crew_only and agent is not None and any(p.agent == agent for p in parts)
        mine = ids if len(given) == 1 and "requirements" not in g else tuple(dict.fromkeys(map(_number, _list(g.get("requirements")))))
        parts.append(Part(task, agent, want=Want() if crew_only else crew.asked(g, kinds, agent.on if agent else ""), given=_given(g.get("from"), agents, agent),
                          why="" if agent else _task(g.get("why"))[:WHY_CHARS], area=_area(g.get("area")), requirements=mine,
                          label=_line(g.get("part"), 80) or (agent.name if agent and not again else str(n))))
    agreed = _agreed(plan, parts)
    for i, g in enumerate(given):
        after, wrong = _places(g.get("after"), parts)
        parts[i] = replace(parts[i], after=after)
        agreed["unknown"] += tuple((f'The part "{parts[i].label}" waits for', x) for x in wrong)
    if crew_only:
        parts = _in_turn(parts)
    check = plan.get("check")
    return Plan("work", tuple(parts), check is True or isinstance(check, dict), crew.asked(check, kinds) if isinstance(check, dict) else Want(),
                **more, **agreed, strangers=tuple(dict.fromkeys(strangers)))


def _in_turn(parts: list[Part]) -> list[Part]:
    """Several parts of one agent are done one after the other, each from the work of the one before."""
    out, last, needs = list(parts), {}, before(parts)
    for n in sorted(range(len(parts)), key=lambda n: len(needs[n])):        # none before what it needs, so nothing gets to wait for itself
        if a := parts[n].agent:
            if a.id in last and last[a.id] not in needs[n]:
                out[n] = replace(parts[n], after=(*parts[n].after, last[a.id]))
            last[a.id] = n
    return out


def _wishes(given: object) -> tuple[Requirement, ...]:
    out = []
    for n, r in enumerate(_list(given), 1):
        r = r if isinstance(r, dict) else {"words": r}
        proof = _line(r.get("proof"), 20).lower()
        out.append(Requirement(_number(r.get("id")) or n, _line(r.get("words"), WORDS_CHARS), proof if proof in PROOFS else "look",
                               _line(r.get("expect"), WORDS_CHARS)))
    return tuple(out)


def _agreed(plan: dict, parts) -> dict[str, tuple]:
    """The interfaces, and what they name that is no part. One that names nobody is for all."""
    out, unknown = [], ()
    for x in _list(plan.get("interfaces")):
        x = x if isinstance(x, dict) else {"spec": x}
        name, spec = _line(x.get("name"), WHY_CHARS), _task(x.get("spec"))[:SPEC_CHARS]
        if name or spec:
            found, wrong = _places(x.get("between"), parts)
            out.append(Interface(name, tuple(parts[i].label for i in found) or tuple(p.label for p in parts), spec or name))
            unknown += tuple((f'The interface "{name}" is for', w) for w in wrong)
    return {"interfaces": tuple(out), "unknown": unknown}


def _places(names: object, parts) -> tuple[tuple[int, ...], list[str]]:
    """The parts that are meant: by their label, their agent's name or their place; and the names that are none."""
    known: dict[str, int] = {}
    for called in ([p.label for p in parts], [p.agent.name if p.agent else "" for p in parts], [str(n + 1) for n in range(len(parts))]):
        for i, name in enumerate(called):
            known.setdefault(name.lower(), i)
    asked = [n for x in _list(names) if (n := _line(str(x), 80))]
    return tuple(dict.fromkeys(known[n.lower()] for n in asked if n.lower() in known)), [n for n in asked if n.lower() not in known]


def _given(names: object, agents: tuple[AgentView, ...], taker: AgentView | None) -> tuple[AgentView, ...]:
    """The agents of a "from"; names that nobody has, and its own, are left out."""
    asked = [names] if isinstance(names, str) else names if isinstance(names, list) else []
    known = {a.name.lower(): a for a in agents if a != taker}
    return tuple(dict.fromkeys(known[n] for x in asked if (n := str(x).strip().lower()) in known))


def _task(text: object) -> str:
    # JSON can hold halves of characters, which nothing else takes
    return text.replace("\0", "").encode("utf-8", "ignore").decode().strip()[:MAX_TASK] if isinstance(text, str) else ""


def _line(text: object, most: int) -> str:
    return "".join(c for c in " ".join(_task(text).split()) if c.isprintable())[:most].strip()


def _list(x: object) -> list:
    return x if isinstance(x, list) else [] if x is None else [x]


def _number(x: object) -> int:
    """0: it is none."""
    n = int(x) if isinstance(x, str) and x.isascii() and x.isdigit() and len(x) < 5 else x
    return n if type(n) is int and 1 <= n <= MAX_NUMBER else 0


def _area(given: object) -> tuple[str, ...]:
    out = []
    for x in _list(given):
        names = _line(x, PATTERN_CHARS).replace("\\", "/").removeprefix("/work/repo").split("/")
        if (names != [""] or str(x).strip()) and ".." not in names and not names[0].startswith("!"):
            out.append("/".join(n for n in names if n not in ("", ".")) or "**")
    return tuple(dict.fromkeys(out))[:MAX_PATTERNS]


# ---------------------------------------------------------------- what is wrong with it

def problems(plan: Plan, message: str, agents: tuple[AgentView, ...]) -> tuple[str, ...]:
    """Why this plan cannot be carried out, for the orchestrator; () if it can. `message`: all that the person wrote."""
    out, ids = [], [r.id for r in plan.requirements]
    taken = {n for p in plan.parts for n in p.requirements}
    out += [f"Several requirements have the number {n}." for n in dict.fromkeys(n for n in ids if ids.count(n) > 1)]
    for r in plan.requirements:
        if not is_quote(r.words, message):
            out.append(f'The words of requirement {r.id} are not in what the person wrote: "{_short(r.words)}". Copy theirs, and leave some out only with "...".')
        if r.id not in taken:
            out.append(f'No part has requirement {r.id}, "{_short(r.words)}".')
    out += [f'The part "{p.label}" has a requirement that is not in the list.' for p in plan.parts if set(p.requirements) - set(ids)]
    labels = [p.label.lower() for p in plan.parts]
    out += [f'Several parts are called "{n}".' for n in dict.fromkeys(n for n in labels if labels.count(n) > 1)]
    if plan.strangers:
        out.append(f"There is no {' and no '.join(f'"{x}"' for x in plan.strangers)} that can get a part. The person named the agents, and you can start no others: "
                   f"{', '.join(a.name for a in agents)}.")
    there = {a.name.lower() for a in agents}
    out += [f'{who} "{whom}", ' + ("an agent that has no part in this plan." if whom.lower() in there else "and no part is called so.")
            for who, whom in plan.unknown]
    for i, p in enumerate(plan.parts):
        for q in plan.parts[i + 1:]:
            if both := next(((a, b) for a in p.area for b in q.area if areas.overlap(a, b)), None):
                out.append(f'The areas of "{p.label}" and "{q.label}" have files in common: "{both[0]}" and "{both[1]}". Give each file to one part, '
                           "or make one part of both.")
    needs = before(plan.parts)
    if circle := [p.label for i, p in enumerate(plan.parts) if i in needs[i]]:
        out.append(f"Nothing can start here, because each waits for the other: {', '.join(circle)}.")
    out += [f'"{p.label}" waits for "{q.label}", but no interface says what they agree on.' for p in plan.parts for q in (plan.parts[i] for i in p.after)
            if q is not p and (p.agent is None or q.agent != p.agent) and not any({p.label, q.label} <= set(x.between) for x in plan.interfaces)]
    return tuple(out)


def before(parts: tuple[Part, ...]) -> list[set[int]]:
    """For each part, all those that have to be done first. One that is in its own set waits for itself."""
    out = [set(p.after) for p in parts]
    for k in range(len(parts)):
        for mine in out:
            if k in mine:
                mine |= out[k]
    return out


def is_quote(words: str, text: str) -> bool:
    """Whether `words` are in `text`, in this order. Case, punctuation and spaces do not count; "..." stands for words left out."""
    pieces = [x for x in map(_letters, re.split(r"\.{3,}|…", words)) if x]
    if not pieces:                      # only signs
        return bool(words.strip()) and "".join(words.split()) in "".join(text.split())
    said, at = _letters(text), 0
    for x in pieces:
        if (at := said.find(x, at)) < 0:
            return False
        at += len(x)
    return True


def _letters(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum() or unicodedata.category(c)[0] == "M")


def key(words: str) -> str:
    """The same for the same words, however they are written."""
    return _letters(words) or "".join(words.split())


def _short(text: str) -> str:
    return text if len(text) <= 120 else text[:119].rstrip() + "…"


# ---------------------------------------------------------------- plans that code makes

def whole(plan: Plan, message: str) -> Plan:
    """A plan that names no requirement has one: the message, and only the person can tell whether it is met."""
    if plan.requirements or plan.do not in ("work", "compete"):
        return plan
    return replace(plan, requirements=(Requirement(1, message),), parts=tuple(replace(p, requirements=(1,)) for p in plan.parts))


def alone(plan: Plan) -> Plan:
    """The same work for one agent, and nobody else."""
    if plan.do not in ("work", "compete"):
        return plan
    first = next((p for p in plan.parts if p.agent), plan.parts[0])
    given = dict.fromkeys(a for p in plan.parts for a in (*p.given, *((p.agent,) if p.agent else ())) if a != first.agent)
    one = replace(first, task="\n\n".join(dict.fromkeys(p.task for p in plan.parts))[:MAX_TASK], given=tuple(given), after=(),
                  area=tuple(dict.fromkeys(x for p in plan.parts for x in p.area)), requirements=tuple(r.id for r in plan.requirements))
    return replace(plan, do="work", parts=(one,), check=False, checker=Want(), unknown=(),
                   interfaces=tuple(replace(x, between=(one.label,)) for x in plan.interfaces))
