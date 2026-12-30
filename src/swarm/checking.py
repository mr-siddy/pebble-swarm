"""What a checker says at the end of its turn (role `check`, swarm.orchestrator), as far as code takes it. Nothing it says is a
verdict: a risk is only shown to the person, a proof it finds wrong can only make a requirement unproven, and a problem counts
once code has seen its test fail on the result."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from swarm.attached import clip
from swarm.talk import clean

RISKS, RISK_CHARS = 10, 300
UNFINISHED = "The check of the result was not finished."
LATE = "There was no time left to run the tests that the checker wrote."
NOT_RUN = "The tests that the checker wrote could not be run."
_BLOCK = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*(\w*)[^\n]*\n(.*?)^[ \t]*\1[ \t]*$", re.M | re.S)
_REQUIREMENT = re.compile(r"[1-9]\d{0,2}")


@dataclass(frozen=True)
class Found:
    risks: tuple[str, ...] = ()
    wrong: dict[int, str] = field(default_factory=dict)      # requirement -> why its proof is wrong


def _block(said: str) -> tuple[dict, re.Match] | None:
    for m in reversed(list(_BLOCK.finditer(said))):
        if m[2].lower() in ("check", "json", ""):
            try:
                end = json.loads(m[3])
            except (ValueError, RecursionError):
                continue
            if isinstance(end, dict) and end.keys() & {"risks", "proof_wrong"}:
                return end, m
    return None


def read(said: str) -> Found:
    """The block at the end; nothing if there is none that can be read."""
    if (found := _block(said)) is None:
        return Found()
    end, wrong = found[0], {}
    for x in _list(end.get("proof_wrong")):
        x = x if isinstance(x, dict) else {"requirement": x}
        n = x.get("requirement")
        if not isinstance(n, bool) and _REQUIREMENT.fullmatch(str(n)):
            wrong.setdefault(int(n), _line(x.get("why")))
    return Found(tuple(dict.fromkeys(r for x in _list(end.get("risks")) if (r := _line(x))))[:RISKS], wrong)


def words(said: str) -> str:
    """What it said, for people."""
    found = _block(said)
    return said if found is None else (said[:found[1].start()] + said[found[1].end():]).strip()


def doubt(words: str) -> str:
    """Of a test that decides nothing."""
    return _line(f'The checker doubts "{clip(words, 120)}", but its test does not show it.')


def _line(x: object) -> str:
    return clip(" ".join(clean(x).split()), RISK_CHARS)


def _list(x: object) -> list:
    return x if isinstance(x, list) else [] if x is None else [x]
