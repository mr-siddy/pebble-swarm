"""Hidden tests of what the person asked for (design 4.4). An agent that builds nothing writes them from the person's words
and the interfaces, for the project as it was. Whoever builds never sees one: no prompt, container, log line, API answer,
receipt or file of the person holds its text, name or output. A builder hears "Requirement 1 is not met" and what the plan
says can be seen when it is.

The tests are files FOLDER/test_r<number>.py, one for each requirement, and nothing else of that turn is kept. `pack` makes
an archive of them that depends on nothing but their content: the artifact of kind `proof`.

`tried` decides whether they prove anything. On the unchanged project a `test` has to fail three times out of three, and in a
way that says "this is not there yet":

  counts          an assertion; pytest.fail; HTTP 404, 405 or 501; an element that a page does not have; a module, function,
                  command or file that the project does not have, if the person or an interface names it (`named`); a project
                  that cannot be started yet, though the plan says how it will be
  does not count  a syntax error, a missing library, a fixture that breaks, any other exception in the test, a skipped test,
                  a time-out; and a missing name that nobody agreed on: the test guesses, and would fail on right work, too

`keeps` has to pass three times out of three. What is of no use goes back to its writer once, then it is unproven.

`judged` says what a result is worth. Passed is proven. A test that fails is run twice more, and one that then passes decides
nothing: unproven. `failed` needs three failures, and a test that did not get the time it may take shows nothing. The checker
can take a proof away (`withdrawn`), and nobody can grant one.

A project can have two ways to be started: the one that worked for its last result, and the one that the plan gives. Tests of
the running project are tried with each (`together`), because a result is started with whichever works then. What a test shows
of a result counts only if the project was started in a way with which that test was of use before the work (`counted`).

How they run, and what a hostile project could do: Grader.prove and proof_script.py.
"""
from __future__ import annotations

import io
import json
import re
import struct
import tarfile
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from swarm.plans import Requirement
from swarm.sandbox import tar_bytes
from swarm.views import ProofView

FOLDER = ".proof"
SCRIPT = Path(__file__).with_name("proof_script.py").read_text()
MAX_FILE, MAX_FILES = 64 * 1024, 100
RUNS = 3
READY = "ready"
TRIED, CONFIRMED = "tried", "confirmed"         # verdicts of the evidence of stage `proof`
_NAME = re.compile(r"test_r([1-9]\d{0,2})\.py")
_USES_APP, _USES_PAGE = re.compile(rb"\b(app|page)\b"), re.compile(rb"\bpage\b")

# for people: why something is not proven
NOBODY = "nobody could write a test for it"
LEFT_OUT = "no test could be written for it without guessing"
NO_MONEY = "there was no budget left for a test"
NO_TIME = "there was no time left for a test"
NO_AGENT = "no agent was free to write a test"
FLAKY = "its test does not always give the same answer"
USELESS = "its test cannot be run"
GUESSED = "its test uses names that nobody agreed on"
BEFORE = "its test passed before the work began"
BROKEN_BEFORE = "its test failed before the work began"
NOT_RUN = "its test could not be run on the result"
NOT_STARTED = "the project could not be started to test it"
WITHDRAWN = "the checker found its test to be wrong"


def name(n: int) -> str:
    return f"test_r{n}.py"


def shown_as(n: int, nth: int = 1) -> str:
    """How a checker finds a test that it is to judge. `nth`: of the sets that count (Proofs.sets)."""
    return f"hidden_r{n}{f'_{nth}' if nth > 1 else ''}.py"


def testable(requirements: Iterable[Requirement]) -> tuple[Requirement, ...]:
    return tuple(r for r in requirements if r.proof in ("test", "keeps"))


# ---------------------------------------------------------------- the archive

def pack(files: Mapping[str, bytes], wanted: Iterable[int]) -> bytes | None:
    """The tests for these requirements; None if there are none. What is too large or has another name is left out."""
    names = {name(n) for n in wanted}
    keep = {f: data for f, data in files.items() if f in names and data.strip() and len(data) <= MAX_FILE}
    return tar_bytes(dict(sorted(keep.items())[:MAX_FILES]), uid=0) if keep else None


def unpack(archive: bytes) -> dict[int, bytes]:
    out = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for m in tar:
            if m.isreg() and (found := _NAME.fullmatch(m.name)) and m.size <= MAX_FILE:
                out[int(found[1])] = tar.extractfile(m).read()
    return out


def uses_app(tests: Mapping[int, bytes]) -> bool:
    return any(_USES_APP.search(t) for t in tests.values())


def uses_page(tests: Mapping[int, bytes]) -> bool:
    return any(_USES_PAGE.search(t) for t in tests.values())


# ---------------------------------------------------------------- running them

@dataclass(frozen=True)
class Run:
    """One run of the tests of one requirement."""
    kind: str                           # passed | failed | error | slow | unable
    names: tuple[str, ...] = ()         # what the project did not have
    app: bool = False                   # it is only because the project did not start
    said: str = ""                      # for who wrote the test, and nobody else


@dataclass(frozen=True)
class ProofRun:
    """What Grader.prove found. `runs`: requirement -> its runs; one that fails has RUNS of them."""
    runs: Mapping[int, tuple[Run, ...]] = field(default_factory=dict)
    started: bool | None = None         # the project; None: no test needs that, or nobody knows how
    shot: bytes | None = None           # a picture of the start page, PNG


_WORST = ("passed", "failed", "error", "slow", "unable")


def read_report(raw: bytes | None, slow: bool = False) -> Run:
    """What the report of proof_script.py says about one file."""
    try:
        said = json.loads(raw or b"")
        tests, broken = [dict(t) for t in said["tests"]], [str(x) for x in said["broken"]]
        if slow or broken:
            return Run("slow", said="It took too long.") if slow else Run("error", said="It cannot be loaded:\n" + broken[0][-1500:])
        if not tests:
            return Run("error", said="There is no test in it.")
        bad = max(tests, key=lambda t: _WORST.index(t["kind"]))
        names = tuple(dict.fromkeys(str(n) for t in tests if t["kind"] != "passed" for n in t["missing"]))
        return Run(bad["kind"], names, all(t["app"] for t in tests if t["kind"] == "unable") and bad["kind"] == "unable",
                   "" if bad["kind"] == "passed" else f"{bad['name']}: {bad['why']}"[:1500])
    except (ValueError, KeyError, TypeError, AttributeError):
        return Run("slow", said="It took too long.") if slow else Run("unable", said="It ended without a report.")


def named(missing: str, text: str) -> bool:
    """Whether what the project does not have is something that was agreed on: the last part of its name is in `text`."""
    last = re.split(r"[./]", missing.removesuffix(".py"))[-1]
    return bool(last) and re.search(rf"(?<!\w){re.escape(last)}(?!\w)", text) is not None


def tried(asked: Sequence[Requirement], run: ProofRun, tests: Iterable[int], text: str, starts: bool) -> tuple[dict[int, str], dict[int, str]]:
    """What the tests can prove, by their runs on the unchanged project: requirement -> READY or why not, and for its writer
    what is wrong with each that can be put right. `text`: all that was agreed on. `starts`: it is known how to start the project."""
    states, wrong, tests = {}, {}, set(tests)
    for r in asked:
        if r.id not in tests:
            states[r.id] = LEFT_OUT
            continue
        runs = run.runs.get(r.id) or (Run("unable", said="It ended without a report."),)
        kinds = {x.kind for x in runs}
        bad = next((x for x in runs if x.kind != "passed"), None)
        guessed = sorted({n for x in runs for n in x.names if not named(n, text)})
        new = r.proof == "test" and starts and all(x.app for x in runs)       # there is nothing yet that could be started
        why = said = ""
        if any(x.kind == "unable" and not x.app for x in runs):
            why, said = USELESS, "It could not be run to its end:\n" + next(x.said for x in runs if x.kind == "unable" and not x.app)
        elif len(kinds) > 1:
            why, said = FLAKY, "It does not always give the same answer." + (f" Once it said:\n{bad.said}" if bad else "")
        elif r.proof == "keeps":
            if bad:
                why, said = BROKEN_BEFORE, f"It has to pass on the project as it is, and does not:\n{bad.said}"
        elif bad is None:
            why, said = BEFORE, "It passes on the project as it is, so it cannot show that anything was made."
        elif guessed:
            why, said = GUESSED, f"It uses names that neither the person nor an interface gives: {', '.join(guessed)}."
        elif bad.kind != "failed" and not new:
            why, said = USELESS, f"It has to fail with an assertion where the project does not do this yet, and something else goes wrong:\n{bad.said}"
        states[r.id] = why or READY
        if why:
            wrong[r.id] = said
    return states, wrong


def together(asked: Sequence[Requirement], found: Sequence[tuple[dict[int, str], dict[int, str]]]) -> tuple[dict[int, str], dict[int, str]]:
    """`tried` for each way to start the project, as one: a "test" has to be of use with all of them, because it would else pass
    without any work, and a "keeps" with one. After the first way only the tests of the running project were tried."""
    states, wrong = dict(found[0][0]), dict(found[0][1])
    for r in asked:
        for more, said in found[1:]:
            if r.id in more and (more[r.id] == READY) == (r.proof == "keeps") and (states[r.id] == READY) != (r.proof == "keeps"):
                states[r.id] = more[r.id]
                wrong.pop(r.id, None)
                wrong |= {r.id: said[r.id]} if r.id in said else {}
    return states, wrong


def way(start) -> list | None:
    """An environment.Start, as it is stored."""
    return [start.command, start.port] if start is not None else None


def same_way(a: Sequence, b: Sequence) -> bool:
    return a[0] == b[0] and (a[1] == b[1] or not a[1] or not b[1])


def counted(run: ProofRun, asked: Iterable[Requirement], tests: Mapping[int, bytes], start: Sequence | None, ways: Mapping[int, Sequence]) -> ProofRun:
    """What a test of the running project cannot show becomes `unable`, so unproven: that something is new, or that something is
    broken, if it was of no use before the work when the project was started like now, or that was not tried. `ways`: with which it was."""
    keeps, out = {r.id for r in asked if r.proof == "keeps"}, {}
    for n, runs in run.runs.items():
        if not uses_app({n: tests[n]}) or start is not None and any(same_way(start, w) for w in ways.get(n) or ()):
            out[n] = runs
        elif n in keeps and (all(x.kind == "passed" for x in runs) or all(x.app for x in runs)) or n not in keeps and any(x.kind != "passed" for x in runs):
            out[n] = runs
        else:
            out[n] = (Run("unable", said="It was not tried with this way to start the project."),)
    return replace(run, runs=out)


def judged(asked: Sequence[Requirement], states: Mapping[int, str], runs: Sequence[ProofRun], withdrawn: Iterable[int] = (),
           started_before: bool = False) -> dict[str, dict[str, str]]:
    """The state of each requirement of a result, as in evidence.metrics["proof"]["requirements"]. `runs`: one for each set of
    tests, the writer's first, without what was taken back. For one that failed, `why` is all that a builder hears of it."""
    out = {}
    for r in asked:
        found = [_state(r, x.runs[r.id], started_before) for x in runs if r.id in x.runs]
        state, why = next((f for want in ("failed", "unproven") for f in found if f[0] == want), found[0] if found else ("unproven", ""))
        if r.proof == "look" and state != "failed":             # only the person can tell
            state, why = "unproven", WITHDRAWN if r.id in withdrawn else ""
        elif not found and r.id in withdrawn:
            why = WITHDRAWN
        elif not found:
            why = states.get(r.id, NOBODY)
            why = NOT_RUN if why == READY else why
        out[str(r.id)] = {"state": state, "why": why}
    return out


def _state(r: Requirement, runs: Sequence[Run], started_before: bool) -> tuple[str, str]:
    bad = [x for x in runs if x.kind != "passed"]
    if not bad and runs:
        return "proven", ""
    if len(bad) < len(runs):
        return "unproven", FLAKY
    if len(runs) < RUNS or any(x.kind == "unable" and not (x.app and started_before) for x in bad):
        return "unproven", NOT_STARTED if bad and all(x.app for x in bad) else NOT_RUN
    return "failed", r.expect or r.words


def verdict(before: str, found: Mapping[str, Mapping[str, str]]) -> str:
    """With the proofs, of a result that was `before` without them."""
    return "rejected:proof" if before in PROVABLE and any(x["state"] == "failed" for x in found.values()) else before


PROVABLE = ("pass", "inconclusive")             # proofs run only once everything else is fine


def is_picture(data: bytes, most: int) -> bool:
    """A whole PNG of a usual size, and nothing after it. A page of the project made what is in it."""
    if len(data) > most or data[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    at, first = 8, True
    while at + 12 <= len(data):
        size, kind = struct.unpack(">I4s", data[at:at + 8])
        end = at + 12 + size
        if end > len(data) or zlib.crc32(data[at + 4:end - 4]) != struct.unpack(">I", data[end - 4:end])[0] or first != (kind == b"IHDR"):
            return False
        if first and (size != 13 or not all(0 < x <= 4096 for x in struct.unpack(">II", data[at + 8:at + 16]))):
            return False
        if kind == b"IEND":
            return end == len(data)
        at, first = end, False
    return False


# ---------------------------------------------------------------- what is stored

def view(conn: psycopg.Connection, job_id: UUID, objects=None) -> ProofView | None:
    """How the writer's newest tests did on the unchanged project; None as long as none were tried."""
    row = conn.execute("SELECT e.artifact_digest, e.metrics FROM evidence e WHERE e.job_id = %s AND e.stage = 'proof' AND e.verdict = %s "
                       "ORDER BY e.id DESC LIMIT 1", (job_id, TRIED)).fetchone()
    if row is None:
        return None
    m = row["metrics"]
    wrong = {}
    if objects is not None and m.get("log"):
        try:
            wrong = {int(n): str(x) for n, x in json.loads(objects.get(m["log"])).items()}
        except Exception:  # noqa: BLE001 - its writer is then told less
            pass
    return ProofView(row["artifact_digest"], {int(n): s for n, s in m["states"].items()}, {n: wrong.get(n, "") for n in map(int, m.get("wrong") or ())},
                     bool(m.get("started")))


def untried(conn: psycopg.Connection, job_id: UUID) -> str | None:
    """The writer's tests that were not tried yet."""
    row = conn.execute(
        "SELECT a.result->>'proof_digest' AS digest FROM attempts a JOIN tasks t ON t.id = a.task_id "
        "WHERE a.job_id = %s AND t.role = 'proof' AND a.state = 'succeeded' AND a.result->>'proof_digest' IS NOT NULL ORDER BY a.created_at DESC, a.id DESC LIMIT 1",
        (job_id,)).fetchone()
    if row is None or conn.execute("SELECT 1 FROM evidence WHERE job_id = %s AND stage = 'proof' AND artifact_digest = %s AND verdict = %s",
                                   (job_id, row["digest"], TRIED)).fetchone():
        return None
    return row["digest"]


def of_round(conn: psycopg.Connection, job_id: UUID) -> tuple[str, ...]:
    """All sets of tests that count for this round: the writer's, as they are now, then those of checkers that were confirmed.
    To confirm one is to store evidence of stage `proof` and verdict CONFIRMED for its archive, which then holds only tests that
    failed on a result three times out of three. Its metrics say under "by" which attempt left it, and under "starts" how the project was started for that: {"1": [way(start)]}.
    Without it, a "test" of the running project can fail a result but prove nothing, and a "keeps" can prove but not fail."""
    own = view(conn, job_id)
    rows = conn.execute("SELECT artifact_digest FROM evidence WHERE job_id = %s AND stage = 'proof' AND verdict = %s ORDER BY id", (job_id, CONFIRMED)).fetchall()
    return tuple(dict.fromkeys([*([own.digest] if own and own.digest else []), *(r["artifact_digest"] for r in rows)]))


@dataclass(frozen=True)
class Proofs:
    """What counts for the results of a round now."""
    asked: tuple[Requirement, ...]
    states: Mapping[int, str]           # as in ProofView
    started: bool                       # the unchanged project could be started
    sets: tuple[tuple[str, tuple[Requirement, ...]], ...]       # the archives, and what each is to show: without what was taken back
    withdrawn: frozenset[int]           # requirements of which a proof was taken back
    ways: Mapping[str, Mapping[int, Sequence]] = field(default_factory=dict)      # archive -> requirement -> see `counted`


def now(conn: psycopg.Connection, job_id: UUID, states: Mapping[int, str]) -> Proofs:
    """`states`: why there are no tests, if there are none (orchestrator.proofs)."""
    own, wanted = view(conn, job_id), asked(conn, job_id)
    states = own.states if own else states
    ready = tuple(r for r in wanted if states.get(r.id) == READY)
    gone = withdrawn(conn, job_id)
    sets = [(d, tuple(r for r in (ready if own and d == own.digest else wanted) if d not in gone.get(r.id, ()))) for d in of_round(conn, job_id)]
    ways: dict[str, dict[int, list]] = {}
    for r in conn.execute("SELECT artifact_digest, metrics->'starts' AS starts FROM evidence WHERE job_id = %s AND stage = 'proof'", (job_id,)).fetchall():
        for n, w in (r["starts"] or {}).items():
            ways.setdefault(r["artifact_digest"], {}).setdefault(int(n), []).extend(w)
    return Proofs(wanted, states, bool(own and own.started), tuple(x for x in sets if x[1]), frozenset(gone), ways)


def detail(p: Proofs, runs: Sequence[ProofRun], before: str) -> dict[str, Any]:
    """evidence.metrics["proof"]. `before`: the verdict without the proofs."""
    return {"requirements": judged(p.asked, p.states, runs, p.withdrawn, p.started), "sets": _sets(p), "withdrawn": sorted(p.withdrawn),
            "before": before}


def _sets(p: Proofs) -> list:
    return [[d, [r.id for r in wanted]] for d, wanted in p.sets]


def withdrawn(conn: psycopg.Connection, job_id: UUID) -> dict[int, set[str]]:
    """Requirements whose proof a checker called wrong, and the archives of which that is said: those that were there when it
    looked. What it left itself, and what comes later, counts."""
    rows = conn.execute("SELECT a.id, a.result->'proof_wrong' AS said FROM attempts a JOIN tasks t ON t.id = a.task_id "
                        "WHERE a.job_id = %s AND t.role = 'check' AND a.state = 'succeeded' ORDER BY a.created_at, a.id", (job_id,)).fetchall()
    nth = {str(r["id"]): n for n, r in enumerate(rows)}
    left = {d: -1 for d in of_round(conn, job_id)}           # by which of them; -1: before all
    for r in conn.execute("SELECT artifact_digest, metrics->>'by' AS by FROM evidence WHERE job_id = %s AND stage = 'proof' AND verdict = %s ORDER BY id",
                          (job_id, CONFIRMED)).fetchall():
        left[r["artifact_digest"]] = nth.get(r["by"], -1)
    out: dict[int, set[str]] = {}
    for at, r in enumerate(rows):
        for n in r["said"] if isinstance(r["said"], list) else ():
            if type(n) is int:
                out.setdefault(n, set()).update(d for d, by in left.items() if by < at)
    return out


def asked(conn: psycopg.Connection, job_id: UUID) -> tuple[Requirement, ...]:
    """What the plan of the round says is to be met."""
    return tuple(Requirement(r["number"], r["words"], r["proof"], r["expect"])
                 for r in conn.execute("SELECT number, words, proof, expect FROM requirements WHERE job_id = %s ORDER BY number", (job_id,)).fetchall())


def shown(run: ProofRun, text: str) -> tuple[set[int], set[int]]:
    """What a checker's tests say of the result it looked at: the requirements for which they show a problem, and those for which
    they can decide nothing. A problem has to fail three times out of three, by an assertion, and not only because of a name that
    is not in `text`, all that was agreed on. A test that passes shows that there is none."""
    problems, useless = set(), set()
    for n, runs in run.runs.items():
        if all(x.kind == "failed" for x in runs) and len(runs) >= RUNS and all(named(m, text) for x in runs for m in x.names):
            problems.add(n)
        elif not runs or any(x.kind != "passed" for x in runs):
            useless.add(n)
    return problems, useless


def unseen(conn: psycopg.Connection, job_id: UUID) -> dict[str, Any] | None:
    """A checker's tests that did not run on its result yet: `id` of its attempt, `tests` and `result`, both digests."""
    return conn.execute(
        "SELECT a.id, a.result->>'proof_digest' AS tests, t.parent_digest AS result FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s "
        "AND t.role = 'check' AND a.state = 'succeeded' AND a.result->>'proof_digest' IS NOT NULL AND a.result->'shown' IS NULL ORDER BY a.created_at, a.id LIMIT 1",
        (job_id,)).fetchone()


def stale(found: Mapping[str, Any], p: Proofs) -> bool:
    """Whether a result was judged without what counts now."""
    return found.get("sets") != _sets(p) or found.get("withdrawn") != sorted(p.withdrawn)


def stands(found: Mapping[str, Any], p: Proofs) -> bool:
    """Whether a result that failed did so by a proof that still counts."""
    def of(sets, n: int) -> set[str]:
        return {d for d, wanted in sets if n in wanted}
    return any(x["state"] == "failed" and of(found.get("sets") or (), int(n)) <= of(_sets(p), int(n)) for n, x in found["requirements"].items())
