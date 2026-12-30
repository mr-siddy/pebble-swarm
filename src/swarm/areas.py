"""Which files are whose, as patterns: `*` and `?` stay within one name, `**` goes through folders, `{a,b}` is one of the two,
and everything else is meant as it is written, `[id]` too. A pattern also has what is below it, so `src` is `src/**`. Pure."""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Iterable

from swarm.views import AgentView

_ONE_OF = re.compile(r"\{([^{}]*,[^{}]*)\}")
MOST = 64                        # patterns that one with `{a,b}` stands for; what is left of them counts as `*`


def overlap(a: str, b: str) -> bool:
    """Whether a file can belong to both."""
    return any(_meet(x, y) for x in _spread(a) for y in _spread(b))


def covers(a: str, b: str) -> bool:
    """Whether each file of `b` belongs to `a`."""
    return all(any(_inside(x, y) for x in _spread(a)) for y in _spread(b))


def owned(area: Iterable[str], agent: AgentView, agents: Iterable[AgentView]) -> tuple[float, float]:
    """How much of `area` is the agent's, from 0 to 1, and how closely its own patterns fit. A pattern within one it was given is
    all its own; else it has that share of what all `agents` were given or have changed there."""
    share = close = n = 0
    for p in area:
        n += 1
        if fit := max((len(q) for q in agent.area if covers(q, p)), default=0):
            share, close = share + 1, close + fit
            continue
        there = {x for a in (agent, *agents) for x in (*a.area, *a.files) if covers(p, x)}
        share += len(there & {*agent.area, *agent.files}) / len(there) if there else 0
    return (share / n, close / n) if n else (0.0, 0.0)


@lru_cache(4096)
def _spread(pattern: str) -> tuple[tuple[str, ...], ...]:
    """The patterns without `{a,b}`, each as its names from the top folder on."""
    todo, out = [pattern], []
    while todo:
        p = todo.pop()
        if not (m := _ONE_OF.search(p)):
            out.append(_names(p))
        elif len(todo) + len(out) < MOST:
            todo += [p[:m.start()] + x + p[m.end():] for x in m[1].split(",")]
        else:
            todo.append(_ONE_OF.sub("*", p))
    return tuple(out)


def _names(pattern: str) -> tuple[str, ...]:
    out: list[str] = []
    for name in filter(None, pattern.split("/")):
        if "**" not in name or name == "**":
            out.append(name)
        else:                    # `**.py` is a file of any folder
            first, last = name.split("**", 1)[0], name.rsplit("**", 1)[1]
            out += [*([first + "*"] if first else []), "**", *(["*" + last] if last else [])]
    return (*out, "**")


@lru_cache(65_536)
def _meet(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if a[:1] == ("**",):
        return _meet(a[1:], b) or bool(b) and _meet(a, b[1:])
    if b[:1] == ("**",):
        return _meet(b, a)
    return a == b if not a or not b else _names_meet(a[0], b[0]) and _meet(a[1:], b[1:])


@lru_cache(65_536)
def _names_meet(a: str, b: str) -> bool:
    if a[:1] == "*":
        return _names_meet(a[1:], b) or bool(b) and _names_meet(a, b[1:])
    if b[:1] == "*":
        return _names_meet(b, a)
    return a == b if not a or not b else (a[0] == b[0] or "?" in (a[0], b[0])) and _names_meet(a[1:], b[1:])


@lru_cache(65_536)
def _inside(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if a[:1] == ("**",):
        return _inside(a[1:], b) or bool(b) and _inside(a, b[1:])
    return a == b if not a or not b else b[0] != "**" and _name_inside(a[0], b[0]) and _inside(a[1:], b[1:])


@lru_cache(65_536)
def _name_inside(a: str, b: str) -> bool:
    if a[:1] == "*":
        return _name_inside(a[1:], b) or bool(b) and _name_inside(a, b[1:])
    return a == b if not a or not b else (a[0] == b[0] or a[0] == "?" and b[0] != "*") and _name_inside(a[1:], b[1:])
