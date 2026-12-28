"""Open tasks: judged by the project's own tests, in real containers."""
from __future__ import annotations

import pytest

from swarm import chats
from swarm.grader import Grader
from swarm.runner import public_metrics
from swarm.tasks import load_task
from tests.task_factory import diff_for, git

pytestmark = pytest.mark.docker

GOOD = "def test_a():\n    assert 1 + 1 == 2\n\ndef test_b():\n    assert True\n"
MIXED = "def test_known():\n    assert False\n\ndef test_b():\n    from app import f\n    assert f() == 1\n"


@pytest.fixture
def grader(sandbox, task_image):  # noqa: ARG001
    return Grader(sandbox)


def project(tmp_path, files):
    src = tmp_path / "src"
    src.mkdir()
    for name, text in files.items():
        (src / name).write_text(text)
    repo = tmp_path / "c" / "repo"
    chats.make_repo(repo, src)
    git(repo, "reset", "-q", "--hard")          # diff_for needs a work tree; a chat's repository has none
    root = tmp_path / "c" / "tasks" / "1" / "typed"
    chats.write_task(root, git(repo, "rev-parse", "HEAD"), "Do it")
    return load_task(root), repo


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
