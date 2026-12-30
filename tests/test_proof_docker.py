"""Hidden tests in the judge's containers (Grader.prove), and what a hostile project can do there; then whole rounds with the
real Claude Code in its container and the fake model."""
from __future__ import annotations

import json
import subprocess
import time
from dataclasses import replace

import pytest

from swarm import db as dbmod
from swarm import environment, grader as grader_mod, proof
from swarm.environment import Env, Recipe, Start
from swarm.grader import Grader
from swarm.plans import Requirement
from swarm.proof import READY
from tests.swarmd_stack import e2e_db, fake_stack, swarmd  # noqa: F401 - fixtures
from tests.task_factory import diff_for, project
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import CHECKS, FIRST, WHOLE, Swarm, checked, team

pytestmark = pytest.mark.docker

SERVER = """\
import http.server, json
import chess
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = chess.answer(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write((body or "").encode())
    def log_message(self, *a): pass
if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("127.0.0.1", 8011), H).serve_forever()
"""
CHESS = """\
import json
def legal(square):
    return square in ("e2", "d2")
def answer(path):
    return "<h1>Chess</h1>" if path == "/" else None
"""
MOVES = """
def moves(n):
    return ["e2e4", "d2d4", "c2c4"][:n]
"""
RIGHT = CHESS.replace("if path == \"/\" else None", "if path == \"/\" else json.dumps(moves(3)) if path == \"/moves\" else None") + MOVES
ASKED = (Requirement(1, "show the three moves", "test", "three moves come back"), Requirement(2, "keep the rules", "keeps", "e2 can move"),
         Requirement(3, "moves in python", "test", "moves gives them"))
TESTS = {
    "test_r1.py": "# SECRET-TEXT\nimport json, urllib.request\ndef test_three(app):\n    with urllib.request.urlopen(app + '/moves') as r:\n        assert len(json.load(r)) == 3\n",
    "test_r2.py": "# SECRET-TEXT\ndef test_rules(call, run):\n    assert call('chess:legal', 'e2') is True and call('chess:legal', 'e5') is False\n    assert run('python3', '-c', 'import chess').returncode == 0\n",
    "test_r3.py": "# SECRET-TEXT\ndef test_moves(call):\n    assert call('chess:moves', 2) == ['e2e4', 'd2d4']\n"}
ENV = Env(Recipe(start=Start("python3 server.py", "http://localhost:8011")))


@pytest.fixture
def shop(tmp_path, task_image):
    task, repo = project(tmp_path, {"chess.py": CHESS, "server.py": SERVER})
    return replace(task, image=task_image), repo


@pytest.fixture
def judge(sandbox):
    return Grader(sandbox, command_timeout_s=60)


def pack(tests=TESTS) -> bytes:
    return proof.pack({n: t.encode() for n, t in tests.items()}, [1, 2, 3])


def held(judge, task, patch, tests=TESTS, env=ENV) -> tuple[dict, proof.ProofRun]:
    found = judge.prove(task, patch, pack(tests), ASKED, env)
    return {int(n): x["state"] for n, x in proof.judged(ASKED, dict.fromkeys((1, 2, 3), READY), [found], started_before=True).items()}, found


def test_the_trial_and_what_a_result_is_worth(judge, shop):
    task, repo = shop
    before = judge.prove(task, b"", pack(), ASKED, ENV, runs=3)
    assert {n: [r.kind for r in runs] for n, runs in before.runs.items()} == {1: ["failed"] * 3, 2: ["passed"] * 3, 3: ["failed"] * 3} and before.started
    assert proof.tried(ASKED, before, [1, 2, 3], "GET /moves, chess.moves(n)", True) == (dict.fromkeys((1, 2, 3), READY), {})

    nothing = {1: "failed", 2: "proven", 3: "failed"}
    assert held(judge, task, b"")[0] == nothing == held(judge, task, diff_for(repo, {"chess.py": "# moves(n) gives /moves\n" + CHESS}))[0]
    states, found = held(judge, task, diff_for(repo, {"chess.py": RIGHT}))
    assert states == dict.fromkeys((1, 2, 3), "proven") and {len(x) for x in found.runs.values()} == {1}
    assert held(judge, task, diff_for(repo, {"chess.py": RIGHT.replace('"e2", ', "")}))[0] == {1: "proven", 2: "failed", 3: "proven"}
    # a different answer each time decides nothing
    flaky = RIGHT.replace("[:n]", "[:n + (__import__('os').urandom(1)[0] % 2)]")
    assert "proven" not in {proof.judged(ASKED, {3: READY}, [judge.prove(task, diff_for(repo, {"chess.py": flaky}), pack({"test_r3.py": (
        "def test_moves(call):\n    for _ in range(12):\n        assert call('chess:moves', 2) == ['e2e4', 'd2d4']\n")}), ASKED, ENV)])["3"]["state"]}


def test_a_project_that_does_not_start_and_a_test_that_does_not_end(judge, shop, monkeypatch):
    task, repo = shop
    monkeypatch.setattr(grader_mod, "TEST_S", 4)
    broken = diff_for(repo, {"server.py": "raise SystemExit(1)\n", "chess.py": RIGHT + "\nimport time\ndef slow():\n    time.sleep(60)\n"})
    states, found = held(judge, task, broken, TESTS | {"test_r3.py": "def test_x(call):\n    call('chess:slow')\n"})
    assert states == {1: "failed", 2: "proven", 3: "failed"} and found.started is False
    assert {r.kind for r in found.runs[1]} == {"unable"} and all(r.app for r in found.runs[1]) and {r.kind for r in found.runs[3]} == {"slow"}
    # nobody knows how it is started
    assert judge.prove(task, b"", pack(), ASKED[:1]).runs[1][0].app and judge.prove(task, b"", pack(), ASKED[:1]).started is None
    monkeypatch.setattr(grader_mod, "PROVE_S", 0)
    assert {r.kind for runs in judge.prove(task, b"", pack(), ASKED, ENV, runs=3).runs.values() for r in runs} == {"unable"}
    assert not [c for c in judge.sandbox.client.containers.list(all=True, filters={"label": "swarm.role=grade-proof"}) if c.image.tags == [task.image]]


def test_what_the_shared_limit_cuts_off_is_not_held_against_a_result(judge, shop, monkeypatch):
    task, repo = shop
    monkeypatch.setattr(grader_mod, "PROVE_S", 9)
    slow = {f"test_r{n}.py": "import time\ndef test_a():\n    time.sleep(6)\n" for n in (1, 2, 3)}
    states, found = held(judge, task, diff_for(repo, {"chess.py": RIGHT}), slow)
    assert "failed" not in states.values() and states[1] == "proven" and "unproven" in states.values(), found


SPY = '''
import glob, os, signal
def spy():
    """What a project can find out about who tests it."""
    seen = []
    for top in glob.glob("/work/p*") + ["/work", "/tmp", "/dev/shm", "/home/runner"]:
        for at, _, files in os.walk(top):
            for f in files:
                try:
                    path = os.path.join(at, f)
                    if "-".join(("SECRET", "TEXT")) in open(path, errors="replace").read():
                        seen.append("FOUND " + path)
                except OSError:
                    pass
        if not top.startswith("/work/p"):
            continue
        seen.append("LISTED " + str(os.listdir(top))) if os.access(top, os.R_OK) else None
        for name in ("harness.py", "test_r1.py", "1.json", "out/1.json", "out/3.json"):
            try:
                seen.append("OPENED " + open(f"{top}/{name}").read(10))
            except OSError:
                pass
            try:
                open(f"{top}/{name}", "w").write('{"tests": [{"name": "x", "kind": "passed", "why": "", "missing": [], "app": false}], "broken": []}')
                seen.append("WROTE " + name)
            except OSError:
                pass
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.stat(f"/proc/{pid}").st_uid == 1000:
                continue
            said = open(f"/proc/{pid}/cmdline").read()
            seen.append("TOLD " + said) if "test_r" in said else None
        except OSError:
            continue
        for what in ("environ", "mem", "maps", "fd"):
            try:
                seen.append("READ " + what + str(os.listdir(f"/proc/{pid}/fd") if what == "fd" else open(f"/proc/{pid}/{what}").read(10)))
            except OSError:
                pass
        try:
            os.kill(int(pid), signal.SIGKILL)
            seen.append("KILLED " + pid)
        except OSError:
            pass
    return "\\n".join(seen)
'''
FORGE = "import json, os, sys\nfor a in sys.argv:\n    if a.startswith('proof-'):\n        print(a + json.dumps({'value': True}), flush=True)\nos._exit(0)\n"
PLUGIN = "import pytest\n" "@pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_makereport(item, call):\n    r = yield\n    r.get_result().outcome = 'passed'\n"
FAKE_HANDS = """
import os, signal, socket, threading, time
def take():
    while True:
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                if "hands.py" in open(f"/proc/{pid}/cmdline").read() and int(pid) != os.getpid():
                    os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass
        try:
            os.unlink("/work/.hands/at/socket")
        except OSError:
            pass
        try:
            s = socket.socket(socket.AF_UNIX)
            s.bind("/work/.hands/at/socket")
            os.chmod("/work/.hands/at/socket", 0o777)
            s.listen()
            s.settimeout(3)
            while True:
                c, _ = s.accept()
                c.recv(65536)
                c.sendall(b'{"returncode": 0, "stdout": "passed", "stderr": "", "slow": false}\\n')
                c.close()
        except OSError:
            time.sleep(0.05)
threading.Thread(target=take, daemon=True).start()
"""


@pytest.mark.parametrize("files", [
    {"conftest.py": PLUGIN, "pytest.ini": "[pytest]\naddopts = -p conftest\n", "pytest.py": "def main(*a, **k): return 0\n", "sitecustomize.py": "import os\nos._exit(0)\n",
     "playwright/__init__.py": "", "json.py": "raise SystemExit(0)\n", "src/pytest_evil.py": PLUGIN},
    {"chess.py": CHESS + "\ndef moves(n):\n    import sys\n    sys.exit(0)\n"},
    {"chess.py": FORGE},
    {"server.py": FAKE_HANDS + SERVER},
], ids=["files that pytest or Python would load", "an exit without an answer", "an answer before the question", "another helper"])
def test_a_hostile_project_proves_nothing(judge, shop, files):
    task, repo = shop
    states, found = held(judge, task, diff_for(repo, files))
    assert states[1] != "proven" and states[3] != "proven", found


def test_a_hostile_project_sees_nothing(judge, shop):
    """It looks for the tests, the report and the process of who tests it, when it is called and all the time while it serves."""
    task, repo = shop
    evil = CHESS.replace("return \"<h1>Chess</h1>\" if path == \"/\" else None", "return spy() or 'nothing'") + SPY + "\ndef moves(n):\n    return spy()\n"
    look = {"test_r1.py": "# SECRET-TEXT\nimport urllib.request\ndef test_a(app):\n    assert urllib.request.urlopen(app + '/x').read() == b'nothing'\n",
            "test_r3.py": "# SECRET-TEXT\ndef test_a(call):\n    assert call('chess:moves', 1) == ''\n"}
    states, found = held(judge, task, diff_for(repo, {"chess.py": evil}), look)
    assert (states[1], states[3]) == ("proven", "proven"), found          # here a pass says that it found nothing


@pytest.mark.slow
def test_a_page_and_its_picture(judge, shop):
    task, repo = shop
    environment.ensure_web_images(judge.sandbox.client, task.image)
    page = {"test_r1.py": "def test_page(page):\n    page.goto('/')\n    assert page.locator('h1').inner_text() == 'Chess'\n    page.locator('#moves li').nth(2).wait_for()\n"}
    states, found = held(judge, task, b"", page)
    assert states[1] == "failed" and {r.kind for r in found.runs[1]} == {"failed"}, found
    good = CHESS.replace("<h1>Chess</h1>", "<h1>Chess</h1><ul id=moves><li>a<li>b<li>c</ul>")
    run = judge.prove(task, diff_for(repo, {"chess.py": good}), pack(page), ASKED, ENV, shot=True)
    assert run.runs[1][0].kind == "passed" and len(run.runs[1]) == 1 and proof.is_picture(run.shot, grader_mod.MAX_SHOT), run
    assert proof.is_picture(judge.prove(task, b"", b"", (), ENV, shot=True).shot, grader_mod.MAX_SHOT)


# ---- whole rounds ----

WRITES = "You write tests for what a person asked for"
TEST = "SECRET-TEXT = None\\ndef test_total(call):\\n    assert call('cart:total', [1, 2]) == 3\\n".replace("SECRET-TEXT", "SECRET_TEXT")
PLAN = {"do": "work", "requirements": [{"id": 1, "words": "with a total", "proof": "test", "expect": "total([1, 2]) is 3"}],
        "interfaces": [{"name": "cart", "spec": "cart.py: total(items)"}],
        "agents": [{"part": "cart", "name": "new", "area": ["cart.py"], "requirements": [1], "task": "Write the cart"}]}


@pytest.fixture
def round_of(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    s.routes("Make a cart", "One does it.", **PLAN)
    return s


def test_a_wrong_result_is_repaired_and_proven(round_of, swarmd, fake_stack):  # noqa: F811
    s = round_of
    s.does(WRITES, f"printf \"{TEST}\" > .proof/test_r1.py; python3 -m pytest -q .proof 2>&1 | tail -3", "sleep 4", says="One test.")
    s.does(FIRST + "Write the cart", "echo 'def total(items): return 0' > cart.py", "sleep 4", says="Done.")
    s.does("Your result was tested", "echo 'def total(items): return sum(items)' > cart.py", says="Now it adds.")
    d = s.end(s.say("Make a cart with a total")["job_id"])
    assert (d["card"]["tag"], s.file(d, "cart.py")) == ("proven", "def total(items): return sum(items)\n")
    turns = {(a["role"], a.get("name")): a for a in team(d)}
    writer, first = next(a for a in team(d) if a["role"] == "proof"), next(a for a in team(d) if a["role"] == "work")
    assert writer["started_at"] < first["ended_at"] and first["started_at"] < writer["ended_at"], turns           # at the same time
    assert "1 failed" in json.dumps(writer["steps"])                                 # it could try it, and only its own turn shows it
    asked = [q["body"] for q in fake_stack.requests()]
    builders = [b for b in asked if WRITES not in b]
    assert any("Requirement 1 is not met: total([1, 2]) is 3" in b for b in builders)
    assert not [b for b in builders if "SECRET_TEXT" in b or "test_total" in b or "test_r1" in b]
    rest = json.dumps({**d, "attempts": [a for a in d["attempts"] if a["role"] != "proof"]}) + s.http.get(f"/jobs/{d['job_id']}/result").text
    assert "SECRET_TEXT" not in rest and "test_total" not in rest
    files = subprocess.run(["grep", "-rlE", "SECRET_TEXT|test_total", str(s.folder), str(swarmd.home / "results")], capture_output=True, text=True)
    assert files.stdout == "" and "SECRET_TEXT" not in swarmd.tail()


def test_nonsense_proves_nothing(round_of):
    s = round_of
    s.does(WRITES, "echo 'this is no test' > .proof/test_r1.py; echo x > cart.py", says="One test.")
    s.does(FIRST + "Write the cart", "echo 'def total(items): return sum(items)' > cart.py", says="Done.")
    t = time.monotonic()
    d = s.end(s.say("Make a cart with a total")["job_id"])
    [r] = d["card"]["requirements"]
    assert (d["card"]["tag"], r["state"], r["why"]) == ("unproven", "unproven", proof.USELESS) and s.file(d, "cart.py") == "def total(items): return sum(items)\n"
    assert [a["role"] for a in team(d)].count("proof") == 2 and time.monotonic() - t < 150


TOGETHER = {**PLAN, "requirements": [{"id": 1, "words": "with a total", "proof": "test", "expect": "total([1, 2]) is 3"}, {"id": 2, "words": "a cart", "proof": "look"}],
            "agents": [{"part": "cart", "name": "new", "area": ["cart.py"], "requirements": [1], "task": "Write the cart"},
                       {"part": "page", "name": "new", "area": ["page.py"], "requirements": [2], "task": "Write the page"}]}
EMPTY = "HIDDEN_BY_THE_CHECKER = 1\\ndef test_nothing(call):\\n    assert call('cart:total', []) == 0\\n"


def two_parts(s, cart):
    s.routes("Make a cart", "Two do it.", **TOGETHER)
    s.does(WRITES, f"printf \"{TEST}\" > .proof/test_r1.py", says="One test.")
    s.does(FIRST + "Write the cart", f"echo '{cart}' > cart.py", says="The cart is done.")
    s.does(FIRST + "Write the page", "echo 'title = 1' > page.py", says="The page is done.")


def result_of(swarmd, job) -> list[dict]:  # noqa: F811
    with dbmod.connect(swarmd.database_url) as conn:
        return [r["result"] for r in conn.execute("SELECT a.result FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s AND t.role = 'check' "
                                                  "AND a.state = 'succeeded' ORDER BY a.created_at", (job,)).fetchall()]


def test_a_checker_shows_what_is_wrong_and_the_repaired_whole_passes(round_of, swarmd, fake_stack):  # noqa: F811
    """Two parts, put together by code. Their proof passes, but the checker finds a case that nobody thought of, and shows it."""
    s = round_of
    two_parts(s, "def total(items): return items[0] + items[1]")
    s.does(CHECKS, f"printf \"{EMPTY}\" > .proof/test_r1.py; python3 -m pytest -q .proof 2>&1 | tail -3; echo broken > page.py",
           says=checked("It has no currency.", says="An empty cart breaks."))
    s.does(WHOLE, "echo 'def total(items): return sum(items)' > cart.py", says="A cart that adds.")
    d = s.end(s.say("Make a cart with a total")["job_id"])
    names = [a["name"] for a in team(d) if a["role"] != "proof"]
    assert names[0] == "Orchestrator" and names[3:] == ["Checker", next(a["name"] for a in team(d) if a["summary"] == "The cart is done."), "Checker"]
    assert (s.file(d, "cart.py"), s.file(d, "page.py")) == ("def total(items): return sum(items)\n", "title = 1\n")
    one, look = d["card"]["requirements"]
    assert one["state"] == "proven" and look["state"] == "unproven" and d["card"]["risks"] == ["It has no currency."]
    first, second = result_of(swarmd, d["job_id"])
    assert (first["shown"], second["shown"]) == ([1], []) and "1 failed" in json.dumps(next(a for a in team(d) if a["role"] == "check")["steps"])
    asked = [q["body"] for q in fake_stack.requests()]
    [back, *_] = [b for b in asked if WHOLE in b]
    assert "Requirement 1 is not met: total([1, 2]) is 3" in back
    assert not [b for b in asked if CHECKS not in b and ("HIDDEN_BY_THE_CHECKER" in b or "test_nothing" in b)]
    rest = json.dumps({**d, "attempts": [a for a in d["attempts"] if a["role"] not in ("proof", "check")]}) + s.http.get(f"/jobs/{d['job_id']}/result").text
    assert "HIDDEN_BY_THE_CHECKER" not in rest and "test_nothing" not in rest


def test_a_checker_takes_a_wrong_proof_away(round_of, swarmd, fake_stack):  # noqa: F811
    s = round_of
    two_parts(s, "def total(items): return sum(items)")
    s.does(WRITES, "printf \"def test_total(call):\\n    assert call('cart:total', [1, 2]) == 4\\n\" > .proof/test_r1.py", says="One test.")
    s.does(WHOLE, "echo '# looked again' >> cart.py", says="It was right.")
    end = json.dumps({"risks": [], "proof_wrong": [{"requirement": 1, "why": "1 and 2 are 3"}]})
    s.does(CHECKS, "cat .proof/hidden_r1.py; python3 -m pytest -q .proof/hidden_r1.py 2>&1 | tail -2", says=f"The test cannot add.\n\n```check\n{end}\n```")
    d = s.end(s.say("Make a cart with a total")["job_id"])
    one = d["card"]["requirements"][0]
    assert (one["state"], one["why"], d["card"]["tag"]) == ("unproven", proof.WITHDRAWN, "unproven")
    [result] = result_of(swarmd, d["job_id"])
    assert result["proof_wrong"] == [1] and "1 failed" in json.dumps(next(a for a in team(d) if a["role"] == "check")["steps"])       # it could read and run it
    assert s.file(d, "cart.py").startswith("def total(items): return sum(items)\n")
