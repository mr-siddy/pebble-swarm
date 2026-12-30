"""Hidden tests of what was asked (swarm.proof): what counts as a proof, and who writes them and when. Whole rounds:
test_proof_rounds.py. In containers: test_proof_docker.py."""
from __future__ import annotations

import json
import struct
import subprocess
import sys
import tarfile
import zlib
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import pytest

from swarm import orchestrator, proof, sources
from swarm.plans import Requirement
from swarm.proof import READY, ProofRun, Run
from swarm.strategies import decide
from swarm.views import Freeze, ProofView, RoundView, RunningSession, Stop, SwarmView, Wait
from tests.test_orchestrator import BACK, BOSS, FLINT, FRONT, block, parts, route, s, v
from tests.test_strategy import INC, RCOR, RGATE, uid

TEST, KEEPS, LOOK = Requirement(1, "show moves", "test", "three moves come back"), Requirement(2, "keep chess", "keeps", "chess works"), Requirement(3, "pretty", "look")
FAILED, RBUILD = "rejected:proof", "rejected:build"
F3, P3 = (Run("failed"),) * 3, (Run("passed"),) * 3


# ---- the archive ----

def test_only_tests_of_requirements_are_kept():
    files = {"test_r1.py": b"a", "test_r2.py": b"b", "test_r3.py": b" ", "conftest.py": b"x", "test_r1.pyc": b"x", "test_r01.py": b"x"}
    a = proof.pack(files, [1, 3])
    assert proof.unpack(a) == {1: b"a"} and a == proof.pack(dict(reversed(files.items())), [3, 1])
    assert proof.pack(files, [3]) is None and proof.pack({"test_r1.py": b"x" * (proof.MAX_FILE + 1)}, [1]) is None
    out = BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        link = tarfile.TarInfo("test_r1.py")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    assert proof.unpack(out.getvalue()) == {}


def test_what_is_a_picture():
    def chunk(kind, data=b""):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    def png(w=2, h=1, *more, end=chunk(b"IEND")):
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0\0\0")) + b"".join(more) + end
    assert proof.is_picture(png(), 1000)
    for bad in (png() + b"<script>", png(end=b""), png(99_999), png(0), b"GIF89a", b"", png()[:40], png().replace(b"IDAT", b"IDAX"), png(2, 1, chunk(b"IHDR", b"\0" * 13))):
        assert not proof.is_picture(bad, 1000), bad
    assert not proof.is_picture(png(), 10)


# ---- what they run with ----

def report(folder: Path, test: str, **config) -> Run:
    """What the judge sees of one file of tests, with this folder as the project."""
    at = folder / "p"
    at.mkdir(exist_ok=True)
    (at / "test_r1.py").write_text(test)
    (at / "script.py").write_text(proof.SCRIPT)
    (at / "config.json").write_text(json.dumps({"tests": str(at / "test_r1.py"), "report": str(at / "out.json"), "folder": str(folder), **config}))
    (at / "out.json").unlink(missing_ok=True)
    subprocess.run([sys.executable, "-I", str(at / "script.py"), "judge", str(at / "config.json")], capture_output=True, timeout=60)
    return proof.read_report((at / "out.json").read_bytes() if (at / "out.json").exists() else None)


@pytest.fixture
def project(tmp_path):
    (tmp_path / "shop.py").write_text("import sys\nPRICE = 3\ndef total(items, tax=0):\n    return sum(items) + tax\ndef bad():\n    raise ValueError('no')\n"
                                      "def odd():\n    return {1}\nif __name__ == '__main__':\n    print('hello', sys.stdin.read())\n")
    return tmp_path


@pytest.mark.parametrize("body,kind,names", [
    ("assert call('shop:total', [1, 2], tax=1) == 4 and call('shop:PRICE') == 3", "passed", ()),
    ("r = run('python3', 'shop.py', stdin='you'); assert (r.returncode, r.stdout.split()) == (0, ['hello', 'you'])", "passed", ()),
    ("assert 'PRICE' in read('shop.py')", "passed", ()),
    ("with pytest.raises(AssertionError, match='ValueError: no'): call('shop:bad')", "passed", ()),
    ("assert call('shop:odd') == '{1}'", "passed", ()),
    ("assert call('shop:total', [1]) == 5", "failed", ()),
    ("pytest.fail('no')", "failed", ()),
    ("call('shop:moves')", "failed", ("moves",)),
    ("call('shop.engine:moves')", "failed", ("shop.engine",)),
    ("call('shop:total', [1], vat=2)", "failed", ("vat",)),
    ("read('README.md')", "failed", ("README.md",)),
    ("assert run('python3', '-m', 'basket').returncode == 0", "failed", ("basket",)),
    ("run('no-such-program')", "failed", ("no-such-program",)),
    ("{}['x']", "error", ()),
    ("import shop", "error", ()),
    ("nonsense", "error", ()),
    ("raise urllib.error.HTTPError('u', 404, 'm', {}, None)", "failed", ()),
    ("raise urllib.error.HTTPError('u', 500, 'm', {}, None)", "error", ()),
    ("urllib.request.urlopen('http://127.0.0.1:1/')", "error", ()),
    ("pytest.skip('x')", "unable", ()),
])
def test_what_counts_as_a_failure(project, body, kind, names):
    r = report(project, f"import pytest, urllib.error, urllib.request\ndef test_x(call, run, read):\n    {body}\n")
    assert (r.kind, r.names) == (kind, names), r


def test_a_file_of_tests_counts_as_a_whole(project):
    assert report(project, "def test_a(): pass\ndef test_b(): assert 0\n").kind == "failed"
    assert report(project, "def test_a(): assert 0\ndef test_b(): 1 / 0\n").kind == "error"
    assert report(project, "def test_a(:\n").kind == "error" and report(project, "import nothing_like_this\n").kind == "error"
    assert "no test" in report(project, "x = 1\n").said
    assert report(project, "import pytest\n" "@pytest.fixture\ndef f(): raise KeyError\ndef test_a(f): pass\n").kind == "error"
    assert report(project, "import pytest\n" "@pytest.mark.xfail\ndef test_a(): assert 0\n").kind == "unable"
    assert report(project, "import os\ndef test_a(): os._exit(0)\n").kind == "unable"
    r = report(project, "def test_a(app): pass\n")
    assert (r.kind, r.app) == ("unable", True)
    # what the project brings along for pytest is not looked at
    for name in ("conftest.py", "pytest.py", "p/conftest.py"):
        (project / name).write_text("raise SystemExit")
    assert report(project, "def test_a(run): assert run('true').returncode == 0\n").kind == "passed"


def test_the_writer_can_try_them(project):
    """The same fixtures as conftest.py, beside the tests in the project."""
    there = project / proof.FOLDER
    there.mkdir()
    (project / "serve.py").write_text("import http.server\nhttp.server.HTTPServer(('127.0.0.1', 18734), http.server.SimpleHTTPRequestHandler).serve_forever()\n")
    (there / "conftest.py").write_text(proof.SCRIPT)
    (there / "proof.json").write_text(json.dumps({"start": f"{sys.executable} serve.py", "url": "http://127.0.0.1:18734/"}))
    (there / "test_r1.py").write_text("import urllib.request\ndef test_a(app, call):\n    assert b'PRICE' in urllib.request.urlopen(app + '/shop.py').read()\n    assert call('shop:total', [2]) == 2\n")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", proof.FOLDER], cwd=project, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout


def test_a_report_that_is_none():
    assert {proof.read_report(x).kind for x in (None, b"{", b"[]", b'{"tests": [{"kind": "won"}], "broken": []}')} == {"unable"}
    assert proof.read_report(None, slow=True).kind == "slow"


# ---- on the unchanged project ----

def tried(r, *runs, text="show moves", starts=False):
    states, wrong = proof.tried([r], ProofRun({r.id: tuple(runs)}), [r.id], text, starts)
    return states[r.id], r.id in wrong


def test_what_can_prove_something():
    failed, ok = Run("failed"), Run("passed")
    assert tried(TEST, *F3) == (READY, False) and tried(KEEPS, *P3) == (READY, False)
    assert tried(TEST, *P3) == (proof.BEFORE, True) and tried(KEEPS, *F3) == (proof.BROKEN_BEFORE, True)
    assert tried(TEST, failed, failed, ok) == tried(KEEPS, ok, ok, failed) == (proof.FLAKY, True)
    for bad in (Run("error", said="KeyError: 'x'"), Run("slow"), Run("unable")):
        assert tried(TEST, bad, bad, bad) == (proof.USELESS, True)
    assert tried(TEST) == tried(KEEPS, ok, Run("unable")) == tried(TEST, failed, Run("unable")) == (proof.USELESS, True)
    assert proof.tried([TEST], ProofRun(), [], "", True) == ({1: proof.LEFT_OUT}, {})


def test_a_name_that_nobody_agreed_on():
    guess = (Run("failed", ("chess.engine.likely",)),) * 3
    assert tried(TEST, *guess) == (proof.GUESSED, True) and tried(TEST, *guess, text="GET /likelyhood") == (proof.GUESSED, True)
    assert tried(TEST, *guess, text="engine.likely(board) gives them") == (READY, False)
    assert proof.named("web/moves.ts", "in moves.ts") and proof.named("chess/moves.py", "chess.moves") and not proof.named("", "x")


def test_something_new_that_cannot_be_started_yet():
    no = (Run("unable", app=True),) * 3
    assert tried(TEST, *no, starts=True) == (READY, False) and tried(TEST, *no) == (proof.USELESS, True) and tried(KEEPS, *no, starts=True) == (proof.BROKEN_BEFORE, True)


# ---- on a result ----

def judged(r, *runs, states=None, **kw):
    out = proof.judged([r], states or {r.id: READY}, [ProofRun({r.id: x}) for x in runs], **kw)[str(r.id)]
    return out["state"], out["why"]


def test_what_a_result_is_worth():
    ok, bad, stuck = (Run("passed"),), Run("failed", said="SECRET"), (Run("unable", app=True),) * 3
    assert judged(TEST, ok) == judged(KEEPS, ok) == ("proven", "")
    assert judged(TEST, F3) == ("failed", "three moves come back") and judged(replace(TEST, expect=""), F3) == ("failed", "show moves")
    assert judged(TEST, (bad, Run("passed"), bad)) == ("unproven", proof.FLAKY)
    for kind in ("error", "slow"):
        assert judged(KEEPS, (Run(kind),) * 3)[0] == "failed"
    assert judged(TEST, (Run("unable"),) * 3) == judged(TEST, (bad,)) == judged(TEST, ()) == judged(TEST) == ("unproven", proof.NOT_RUN)
    assert judged(TEST, stuck) == ("unproven", proof.NOT_STARTED) and judged(TEST, stuck, started_before=True)[0] == "failed"
    assert judged(TEST, states={1: proof.FLAKY}) == ("unproven", proof.FLAKY) and judged(TEST, states={9: ""}) == ("unproven", proof.NOBODY)
    # with one of a checker beside it the worse one counts, and what only a person can tell is never proven
    assert judged(TEST, ok, F3)[0] == "failed" and judged(TEST, ok, ok)[0] == "proven" and judged(LOOK, ok) == ("unproven", "") and judged(LOOK, F3)[0] == "failed"
    # one that was taken back is not run any more; what a checker leaves after that counts
    assert judged(TEST, withdrawn=[1]) == ("unproven", proof.WITHDRAWN) and judged(TEST, F3, withdrawn=[1])[0] == "failed"


def test_two_ways_to_start_a_project():
    def both(r, a, b):
        return proof.together([r], [({r.id: x}, {} if x == READY else {r.id: x}) for x in (a, b)])
    assert both(TEST, READY, READY) == ({1: READY}, {}) and both(TEST, READY, proof.BEFORE) == ({1: proof.BEFORE}, {1: proof.BEFORE}) == both(TEST, proof.BEFORE, READY)
    assert both(KEEPS, proof.BROKEN_BEFORE, READY) == ({2: READY}, {}) == both(KEEPS, READY, proof.BROKEN_BEFORE) and both(KEEPS, *[proof.BROKEN_BEFORE] * 2)[1]
    assert proof.together([TEST], [({1: proof.FLAKY}, {1: "x"}), ({}, {})]) == ({1: proof.FLAKY}, {1: "x"})


def test_what_a_test_shows_when_the_project_is_started_in_another_way():
    ok, bad, stuck = (Run("passed"),), F3, (Run("unable", app=True),) * 3
    old, new = ["make old", 80], ["make run", 81]

    def counts(r, runs, start, ways, text=b"def test_a(app): pass"):
        return proof.counted(ProofRun({r.id: runs}), [r], {r.id: text}, start, ways).runs[r.id] == runs
    assert counts(TEST, ok, new, {1: [old, new]}) and counts(TEST, ok, ["make run", 0], {1: [new]}) and counts(TEST, ok, None, {}, b"def test_a(call): pass")
    assert not counts(TEST, ok, new, {1: [old]}) and not counts(TEST, ok, new, {}) and not counts(TEST, ok, ["make run", 82], {1: [new]})
    assert counts(TEST, bad, new, {1: [old]}) and counts(KEEPS, ok, new, {2: [old]}) and counts(KEEPS, stuck, new, {2: [old]}) and not counts(KEEPS, bad, new, {2: [old]})


def test_the_verdict():
    failed, proven = {"1": {"state": "failed", "why": ""}}, {"1": {"state": "proven", "why": ""}}
    assert proof.verdict("pass", failed) == proof.verdict("inconclusive", failed) == FAILED and proof.verdict(RBUILD, failed) == RBUILD
    assert (proof.verdict("pass", proven), proof.verdict("inconclusive", proven)) == ("pass", "inconclusive")


# ---- who writes them, and when ----

ONE = [{"id": 1, "words": "Make a shop", "proof": "test", "expect": "it sells"}]
WORKING, WRITING = RunningSession("work", 0, 1, source="a"), RunningSession("proof", 0, 1)


def plan(*agents, wishes=ONE, **more):
    return route(parts(*(agents or (BACK,)), requirements=wishes, **more))


def w(*sessions, running=(WORKING,), writer="", **kw):
    return v(*sessions, running=running, writer=writer, **kw)


def wrote(n, digest="t", **kw):
    return replace(s(n, None, patch=False, **kw), role="proof", proof_digest=digest)


def written(x):
    return orchestrator.proofs(x, 120, 1)


def test_the_writer_starts_with_the_builders():
    first = decide(w(plan(), running=()))
    d = decide(w(plan()))
    assert first.role == "work" and d.hold_micros < first.hold_micros
    assert (d.role, d.wave, d.lane, d.agent, d.other_than, d.handoff, d.log, d.names, d.session_timeout_s, d.requirements) == ("proof", 1, 0, None, "a", "", "", (), 600, (1,))
    assert decide(w(plan(), running=(WORKING, WRITING))) == Wait() == decide(w(plan(), writer="busy")) == decide(w(plan(), writer="blocked"))
    d = decide(w(plan(BACK, FRONT), running=(WORKING, WRITING)))        # the writer does not take the place of a part
    assert (d.role, d.lane) == ("work", 1)


def test_nobody_writes_tests_of_what_only_a_person_can_tell():
    look = plan(wishes=[{"id": 1, "words": "Make a shop", "proof": "look"}])
    assert decide(w(look)) == Wait() == decide(w(route(block(do="work", agents=[{"name": "new", "task": "x"}])))) and written(w(look)) == ProofView(None)
    assert decide(w(swarm=SwarmView("Make a shop", FLINT, BOSS, (FLINT,)))) == Wait()                          # written to an agent


def test_lost_twice_and_nothing_is_proven():
    lost = [wrote(n, None, lost=True) for n in (2, 3)]
    assert decide(w(plan(), lost[0])).role == "proof" and written(w(plan(), lost[0])) is None
    assert decide(w(plan(), *lost)) == Wait() and written(w(plan(), *lost)) == ProofView(None, {1: proof.NOBODY})
    # one that broke down is a lost one, and one that says there is nothing to test is not
    assert decide(w(plan(), replace(wrote(2, None), cli_ok=False))).role == "proof"
    assert decide(w(plan(), wrote(2, None))) == Wait() and written(w(plan(), wrote(2, None))).states == {1: proof.LEFT_OUT}


def test_what_is_of_no_use_goes_back_once():
    good, bad = ProofView("t", {1: READY}), ProofView("t", {1: proof.FLAKY}, {1: "It says THIS."})
    assert decide(w(plan(), wrote(2))) == Wait() and written(w(plan(), wrote(2))) is None                  # not tried yet
    assert decide(w(plan(), wrote(2), proof=good)) == Wait() and written(w(plan(), wrote(2), proof=good)) == good
    d = decide(w(plan(), wrote(2), proof=bad))
    assert d.role == "proof" and "It says THIS." in d.prompt and written(w(plan(), wrote(2), proof=bad)) is None
    again, twice = replace(bad, digest="u"), (wrote(2), wrote(3, "u"))
    assert decide(w(plan(), *twice, proof=again)) == Wait() and written(w(plan(), *twice, proof=again)) == again
    assert written(w(plan(), *twice, proof=bad)) is None                                                    # the new ones are not tried yet


def test_nothing_waits_for_the_tests_for_ever():
    def why(x):
        return orchestrator.proofs(x, 120, 50_000).states[1]
    x = w(plan())
    assert why(replace(x, writer="blocked")) == proof.NO_AGENT and written(replace(x, writer="busy")) is None
    late = w(plan(), wrote(2), running=(WORKING, WRITING))
    assert written(late) is None and why(replace(late, deadline=x.now + timedelta(seconds=90))) == proof.NO_TIME == why(replace(x, deadline=x.now + timedelta(seconds=500)))
    assert why(replace(x, committed_micros=x.cap_micros)) == proof.NO_MONEY


def test_a_result_that_waits_counts_as_being_made():
    x = w(plan(), s(2, agent=FLINT.id), running=(), writer="blocked")
    assert decide(x) == Freeze("p2")
    waits = orchestrator.held(x, {"p2"})
    assert decide(waits) == Wait() and waits.running_attempts == 1
    several = w(plan(BACK, FRONT), s(2, lane=0), s(3, lane=1), running=())
    race = v(route(block(do="compete", task="x")), s(2, wave=0))
    assert not orchestrator.whole(several, several.sessions[1]) and orchestrator.whole(several, s(4, wave=2)) and orchestrator.whole(x, x.sessions[1])
    assert orchestrator.whole(race, race.sessions[1]) and not orchestrator.whole(x, x.sessions[0]) and not orchestrator.whole(x, wrote(5))


def test_the_builder_hears_the_number_and_what_can_be_seen():
    found = {"proof": {"requirements": {"1": {"state": "failed", "why": "it sells"}, "2": {"state": "proven", "why": ""}}, "sets": ["d1"], "before": "pass"}}
    x = replace(s(2, FAILED, agent=FLINT.id), screen_metrics=found)
    d = decide(v(plan(), x))
    assert d.role == "work" and d.parent_digest == "p2" and "Requirement 1 is not met: it sells" in d.prompt and "d1" not in d.prompt and "Requirement 2" not in d.prompt
    second, third = (replace(x, attempt_id=uid(n), patch_digest=f"p{n}", wave=n - 1) for n in (3, 4))
    looked = replace(s(9, None, wave=9, lane=orchestrator.CHECK, patch=False, parent="p3", agent=None), role="check")
    assert decide(v(plan(), x, second)).role == "check" and decide(v(plan(), x, second, looked)).role == "work"          # is the test itself wrong?
    assert isinstance(decide(v(plan(), x, second, looked, replace(third, wave=10), replace(looked, attempt_id=uid(10), parent_digest="p4", wave=11))), Freeze)          # heard twice


def test_the_best_that_failed_is_there_to_be_taken():
    def end(*verdicts):
        return decide(v(plan(), *(s(n, verdict, wave=n - 1, agent=FLINT.id) for n, verdict in enumerate(verdicts, 2))))
    assert end(RCOR, FAILED, RCOR) == Freeze("p3") and end(RBUILD, RCOR, RBUILD) == Freeze("p3") and end(RBUILD, RGATE, RGATE) == Freeze("p2")
    assert end(RGATE, "rejected:apply", RGATE) == Stop("no_candidate") == end(*["error:screen"] * 3)
    assert end(FAILED, INC) == Freeze("p3")


def test_the_prompt_of_the_writer():
    asked = [*ONE, {"id": 2, "words": "Make a", "proof": "look"}]
    start = {"command": "make run", "url": "http://localhost:1"}
    d = decide(w(plan({**BACK, "task": "SECRET-TASK", "requirements": [1, 2]}, wishes=asked, start=start, assumed=["in euros"]),
                 swarm=SwarmView("Make a shop", None, BOSS, (FLINT,), rounds=(RoundView("As before", questions=("Which?",)),))))
    for there in ("Make a shop", "As before", "it sells", "POST /cart {id}", "`make run`", "http://localhost:1", "in euros", ".proof/test_r1.py"):
        assert there in d.prompt, there
    for hidden in ("SECRET", "Flint", "Requirement 2", "swarm-", "{app}"):
        assert hidden not in d.prompt, hidden
    assert "`make run`" in decide(w(plan(start=start), running=())).prompt         # whoever builds has to make it start like this


def test_another_kind_of_agent_writes_them():
    a, b, c = (sources.JobSource(n, "subscription", x, f"s:{n}", "m", 1) for x, n in (("claude", "a"), ("claude", "b"), ("codex", "c")))
    paid = sources.JobSource("paid", "api", "codex", "openai", "m", None)

    def who(some, maker, blocked=()):
        found = sources.another(some, maker, set(blocked), {})
        return found and found.name
    assert who([a, b, c], "a") == "c" and who([a, b], "a") == "b" and who([a], "a") == "a" and who([a, b, c], "a", {"c"}) == "b" and who([a, b], "a", {"a", "b"}) is None
    assert who([a, c], None) and who([a, paid], "a") == "a"          # no money instead of a plan
