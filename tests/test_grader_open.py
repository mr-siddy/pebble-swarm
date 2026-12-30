"""Open tasks: judged by the project's own tests, in real containers."""
from __future__ import annotations

import json

import pytest

from swarm import environment
from swarm.environment import Env, Start
from swarm.gate import build_candidate
from swarm.grader import Grader
from swarm.runner import public_metrics
from tests.task_factory import diff_for, git, project

pytestmark = pytest.mark.docker

GOOD = "def test_a():\n    assert 1 + 1 == 2\n\ndef test_b():\n    assert True\n"
MIXED = "def test_known():\n    assert False\n\ndef test_b():\n    from app import f\n    assert f() == 1\n"


@pytest.fixture
def grader(sandbox, task_image):  # noqa: ARG001
    return Grader(sandbox)


def judge(grader, task, repo, changes, mode="screen"):
    g = grader.grade(task, diff_for(repo, changes), mode)
    return g.verdict, public_metrics(g).get("visible", {})


def test_empty_project(grader, tmp_path):
    task, repo = project(tmp_path, {})
    base = grader.baseline(task, "screen")
    assert base.ok and base.visible == 0
    verdict, v = judge(grader, task, repo, {"hello.py": "print('hi')\n"})
    assert (verdict, v["tested"], v["executed"]) == ("pass", False, 0)
    assert judge(grader, task, repo, {"hello.py": "print('hi'\n"})[0] == "rejected:build"
    assert judge(grader, task, repo, {"notes with 'quote.md": "# hi\n"})[0] == "pass"
    verdict, v = judge(grader, task, repo, {"hello.py": "x = 1\n", "test_hello.py": "from hello import x\n\ndef test_x():\n    assert x == 1\n"}, "final")
    assert (verdict, v["tested"], v["executed"]) == ("pass", True, 1)
    assert judge(grader, task, repo, {"test_hello.py": "def test_x():\n    assert False\n"})[0] == "rejected:correctness"
    assert judge(grader, task, repo, {"test_hello.py": "import nope\n"})[0] == "rejected:correctness"


def test_existing_tests_must_still_run_and_pass(grader, tmp_path):
    task, repo = project(tmp_path, {"test_x.py": GOOD, "old.py": "print 'python 2'\n"})
    assert judge(grader, task, repo, {"new.py": "x = 1\n"})[0] == "pass"      # a file it did not touch may be broken
    verdict, v = judge(grader, task, repo, {"test_x.py": GOOD.split("\n\n")[0] + "\n"})
    assert verdict == "rejected:correctness" and v["reason"] == "runs 1 tests, the original code runs 2"
    assert judge(grader, task, repo, {"test_x.py": GOOD.replace("== 2", "== 3")})[0] == "rejected:correctness"


def test_failures_the_project_already_had(grader, tmp_path):
    task, repo = project(tmp_path, {"test_x.py": MIXED, "app.py": "def f():\n    return 1\n"})
    base = grader.baseline(task, "screen")
    assert base.visible == 2 and base.failed_total == 1
    verdict, v = judge(grader, task, repo, {"new.py": "x = 1\n"})
    assert verdict == "inconclusive" and v["reason"] == "1 failed, as in the original code"
    assert judge(grader, task, repo, {"app.py": "def f():\n    return 2\n"})[0] == "rejected:correctness"
    # the known one fixed and another broken is still one failure, but a new one
    broken = MIXED.replace("assert False", "assert True")
    assert judge(grader, task, repo, {"test_x.py": broken, "app.py": "def f():\n    return 2\n"})[0] == "rejected:correctness"
    assert judge(grader, task, repo, {"test_x.py": broken})[0] == "pass"


def test_a_project_whose_tests_cannot_run_here_is_passed_as_untested(grader, tmp_path):
    task, repo = project(tmp_path, {"test_x.py": "import numpy\n\ndef test_a():\n    pass\n"})
    base = grader.baseline(task, "screen")
    assert base.ok and base.visible is None
    verdict, v = judge(grader, task, repo, {"new.py": "x = 1\n"}, "final")
    assert (verdict, v["tested"]) == ("pass", False) and "cannot run here" in v["reason"]


# ---------------------------------------------------------------- what else a project has: no packages needed for these

BUILD = """const fs = require('fs')
fs.rmSync('../static/app', {recursive: true, force: true}); fs.mkdirSync('../static/app/deep', {recursive: true})
const main = fs.readFileSync('src/main.js', 'utf8'); new Function(main)
fs.writeFileSync('../static/app/main.js', main); fs.writeFileSync('../static/app/deep/x.js', '1')
"""
SERVER = """import http.server, os, sys
class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if os.path.exists("static/app/main.js") else 500); self.end_headers()
print("listening"); http.server.HTTPServer(("127.0.0.1", 8123), H).serve_forever()
"""
WEB = {"web/package.json": json.dumps({"scripts": {"build": "node build.js", "test": "node --test"}}), "web/build.js": BUILD, "web/src/main.js": "let a = 1\n",
       "web/a.test.js": "require('node:test')('x', () => { require('assert').equal(require('./sum.js')(1, 2), 3) })\n", "web/sum.js": "module.exports = (a, b) => a + b\n",
       "static/app/main.js": "old", "static/app/old-name.js": "old", "static/logo.txt": "logo", "server.py": SERVER, "test_x.py": GOOD}
START = Start("python3 server.py", "http://localhost:8123/")


def env_of(repo, task, patch=b"", start=START) -> Env:
    archive = build_candidate(repo, task.base_commit, patch, ("**",), ()).archive
    base = build_candidate(repo, task.base_commit, b"", ("**",), ()).archive
    return Env(environment.look(archive, environment.settings_of(base), start))


def test_what_worked_in_the_project_must_still_work(grader, tmp_path):
    task, repo = project(tmp_path, WEB)
    env = env_of(repo, task)
    base = grader.baseline(task, "screen", env)
    assert [(c["name"], c["folder"], c["ok"]) for c in base.checks] == [("npm run build", "web", True), ("npm test", "web", True)], base.checks
    assert base.app["started"] and base.app["url"] == START.url and "listening" in base.app["tail"]
    assert base.generated == ("static/app",) and base.visible == 2

    def judged(changes, mode="screen"):
        patch = diff_for(repo, changes)
        g = grader.grade(task, patch, mode, baseline=base if mode == "screen" else None, env=env_of(repo, task, patch), base_env=env)
        m = public_metrics(g)
        return g.verdict, {c["name"]: c for c in m.get("checks", {}).get("list", [])}, m.get("app", {}), m

    verdict, checks, app, m = judged({"web/src/main.js": "let a = 2\n"}, "final")
    assert verdict == "pass" and all(c["ok"] and c["before"] is True and not c["changed_by_patch"] and "text" not in c for c in checks.values())
    assert app["started"] is True and app["before"] is True and m["environment"] == {"key": "", "ok": True, "reason": "", "digest": None}
    assert list(m) == ["gate", "environment", "baseline", "build", "visible", "checks", "app"]

    verdict, checks, _, m = judged({"web/src/main.js": "let a = = 2\n"})        # what version 0.1 accepted
    assert verdict == "rejected:build" and not checks["npm run build"]["ok"] and "SyntaxError" in checks["npm run build"]["tail"] and m["visible"]["tested"]
    assert judged({"web/sum.js": "module.exports = (a, b) => a - b\n"})[0] == "rejected:correctness"
    verdict, _, app, _ = judged({"server.py": "raise SystemExit('no such port')\n"})
    assert verdict == "rejected:correctness" and app["started"] is False and "no such port" in app["tail"]

    # a changed command proves nothing, whatever it says
    lazy = json.dumps({"scripts": {"build": "exit 1", "test": "node --test"}})
    verdict, checks, _, _ = judged({"web/package.json": lazy})
    assert verdict == "pass" and checks["npm run build"]["changed_by_patch"] and not checks["npm run build"]["ok"] and not checks["npm test"]["changed_by_patch"]
    verdict, checks, _, _ = judged({"web/package.json": "{}"})
    assert verdict == "pass" and checks["npm test"] | {"tail": ""} == {"name": "npm test", "folder": "web", "kind": "test", "ok": False, "timed_out": False, "before": True,
                                                                       "changed_by_patch": True, "tail": ""}


def test_what_was_broken_before_rejects_nothing(grader, tmp_path):
    task, repo = project(tmp_path, WEB | {"web/src/main.js": "= 1\n", "server.py": "x\n", "test_x.py": MIXED, "app.py": "def f():\n    return 1\n"})
    env = env_of(repo, task)
    patch = diff_for(repo, {"web/src/main.js": "= 2\n"})
    g = grader.grade(task, patch, "final", env=env, base_env=env)
    assert g.verdict == "inconclusive"                  # as without these checks: a test that failed before still fails
    checks = public_metrics(g)["checks"]["list"]
    assert [(c["ok"], c["before"]) for c in checks] == [(False, False), (True, True)] and public_metrics(g)["app"]["before"] is False
    # and a test that failed before does not hide a check that fails now
    assert grader.grade(task, diff_for(repo, {"web/sum.js": "module.exports = () => 0\n"}), "final", env=env, base_env=env).verdict == "rejected:correctness"


def test_a_start_is_tried_and_generated_files_are_built_again(grader, tmp_path):
    task, repo = project(tmp_path, WEB)
    env = env_of(repo, task, start=None)
    got = grader.starts(task, b"", Start("python3 server.py"), env)
    assert got["tail"].startswith("listening") and got | {"tail": ""} == {"command": "python3 server.py", "url": "http://localhost:8123", "started": True, "tail": ""}
    assert not grader.starts(task, b"", Start("python3 server.py", "http://localhost:9"), env)["started"]
    git(repo, "rm", "-q", "static/app/main.js")
    gone = git(repo, "diff", "--cached", "--binary").encode() + b"\n"
    git(repo, "reset", "-q", "--hard")
    assert "status 500" in grader.starts(task, gone, START)["tail"]
    files, _ = grader.rebuild(task, diff_for(repo, {"web/src/main.js": "let b = 3\n"}), ("static/app",), env)
    assert files == {"static/app/main.js": b"let b = 3\n", "static/app/deep/x.js": b"1"}
    files, said = grader.rebuild(task, diff_for(repo, {"web/src/main.js": "= 3\n"}), ("static/app",), env)
    assert files is None and "SyntaxError" in said


@pytest.mark.parametrize("log, verdict", [("npm error code ETARGET", "rejected:build"), ("npm error code ENOTFOUND", "inconclusive")])
def test_packages_of_a_patch_that_could_not_be_installed(grader, tmp_path, log, verdict):
    task, repo = project(tmp_path, WEB)
    base_env = env_of(repo, task)
    patch = diff_for(repo, {"web/src/main.js": "= 2\n"})
    env = Env(env_of(repo, task, patch).recipe, key="k", ok=False, reason="r", log=log)
    g = grader.grade(task, patch, "screen", baseline=grader.baseline(task, "screen", base_env), env=env, base_env=base_env)
    assert g.verdict == verdict and public_metrics(g)["environment"]["reason"] == "r"
    # it was so before: nothing to blame the patch for
    both = grader.grade(task, diff_for(repo, {"new.txt": "x"}), "screen", env=env, base_env=env)
    assert both.verdict == "pass"
