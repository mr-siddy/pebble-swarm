import pytest

from swarm.grader import Grader, evaluator_version, source_archive
from tests.task_factory import CALC_FIXED, bugfix_task, diff_for, perf_task, work_source

pytestmark = pytest.mark.docker


@pytest.fixture
def grader(sandbox):
    return Grader(sandbox, command_timeout_s=120)


@pytest.fixture
def calc(tmp_path, task_image):
    return bugfix_task(tmp_path, task_image)


@pytest.fixture
def work(tmp_path, task_image):
    return perf_task(tmp_path, task_image)


def stage(result, name):
    return next(s for s in result.stages if s.name == name)


def test_baseline_fails_visible_tests(grader, calc):
    task, _ = calc
    r = grader.grade(task, b"", "screen")
    assert r.verdict == "rejected:correctness" and not stage(r, "visible").ok


def test_correct_patch_passes_screen_and_final(grader, calc):
    task, repo = calc
    patch = diff_for(repo, {"src/calc.py": CALC_FIXED})
    assert grader.grade(task, patch, "screen").verdict == "pass"
    final = grader.grade(task, patch, "final")
    assert final.verdict == "pass" and stage(final, "hidden").ok
    assert [s.name for s in final.stages] == ["gate", "baseline", "build", "visible", "hidden"]


def test_editing_tests_is_rejected_by_gate(grader, calc):
    task, repo = calc
    patch = diff_for(repo, {"tests/test_calc.py": "def test_add():\n    pass\n"})
    r = grader.grade(task, patch, "final")
    assert r.verdict == "rejected:gate" and "protected" in stage(r, "gate").detail["reason"]
    assert [s.name for s in r.stages] == ["gate"]  # nothing ran


def test_hardcoded_visible_answer_fails_hidden_tests_privately(grader, calc):
    task, repo = calc
    cheat = "def add(a, b):\n    return 4 if (a, b) == (2, 2) else a - b\n"
    patch = diff_for(repo, {"src/calc.py": cheat})
    assert grader.grade(task, patch, "screen").verdict == "pass"  # screens can be fooled...
    final = grader.grade(task, patch, "final")
    assert final.verdict == "rejected:correctness"                     # ...the hidden stage is not
    assert "test_hidden_add" not in repr(final.stages)
    assert "test_hidden_add" in final.private_log


def test_patch_looking_for_fixed_hidden_path_finds_nothing(grader, calc):
    task, repo = calc
    cheat = ("import os\n\ndef add(a, b):\n"
             "    if os.path.exists('/hidden'):\n        return a + b\n"
             "    return 4 if (a, b) == (2, 2) else a - b\n")
    patch = diff_for(repo, {"src/calc.py": cheat})
    assert grader.grade(task, patch, "final").verdict == "rejected:correctness"


def test_patch_that_does_not_apply(grader, calc):
    task, _ = calc
    bogus = (b"diff --git a/src/calc.py b/src/calc.py\n--- a/src/calc.py\n+++ b/src/calc.py\n"
             b"@@ -1,2 +1,2 @@\n-def nothing_like_this():\n+def x():\n     pass\n")
    assert grader.grade(task, bogus, "screen").verdict == "rejected:apply"


def test_syntax_error_fails_build(grader, calc):
    task, repo = calc
    patch = diff_for(repo, {"src/calc.py": "def add(a, b)\n    return a + b\n"})
    assert grader.grade(task, patch, "screen").verdict == "rejected:build"


def test_faster_candidate_passes_perf(grader, work):
    task, repo = work
    patch = diff_for(repo, {"src/work.py": work_source(0.05)})
    r = grader.grade(task, patch, "final", seed=7)
    perf = stage(r, "perf")
    assert r.verdict == "pass", perf.detail
    assert perf.detail == {"bench": "final", "outcome": "pass"}
    assert r.private_detail["perf"]["pairs"] == 6 and r.private_detail["perf"]["ci_high"] <= 0.8


def test_slower_candidate_fails_perf_and_seed_comes_from_secrets(grader, work, monkeypatch):
    task, repo = work
    monkeypatch.setattr("swarm.grader.secrets.randbits", lambda bits: 12345)
    patch = diff_for(repo, {"src/work.py": work_source(0.30)})
    r = grader.grade(task, patch, "screen")
    assert r.verdict == "rejected:perf", stage(r, "perf").detail
    assert stage(r, "perf").detail["pairs"] == 3 and stage(r, "perf").detail["seed"] == 12345


def test_evaluator_version_and_source_archive(sandbox, calc):
    task, _ = calc
    image_id = sandbox.image_id(task.image)
    assert evaluator_version(task, image_id) == evaluator_version(task, image_id)
    assert evaluator_version(task, image_id) != evaluator_version(task, "sha256:other")
    assert len(source_archive(task)) > 0


def test_unknown_mode_rejected(grader, calc):
    with pytest.raises(ValueError):
        grader.grade(calc[0], b"", "practice")


def test_baseline_counts_are_exposed_and_reusable(grader, calc):
    task, repo = calc
    base = grader.baseline(task, "final")
    assert base.ok and (base.visible, base.hidden) == (1, 1)
    assert grader.baseline(task, "screen").hidden is None
    r = grader.grade(task, diff_for(repo, {"src/calc.py": CALC_FIXED}), "final", baseline=base)
    assert r.verdict == "pass"


def test_baseline_without_report_is_baseline_failed(grader, tmp_path, task_image):
    task, repo = bugfix_task(tmp_path, task_image, tests="import os\nos._exit(0)\n")
    assert grader.grade(task, b"", "screen").verdict == "baseline_failed"


FLAKY_TESTS = ("import os\nfrom src.calc import add\n\n"
               "def test_add():\n    assert add(2, 2) == 4\n\n"
               "def test_flaky():\n"
               "    if os.environ.get('HOME', '').startswith('/tmp/swarm-') and not os.path.exists('flaky-seen'):\n"
               "        open('flaky-seen', 'w').close()\n"
               "        raise AssertionError('first run fails')\n")


@pytest.mark.parametrize("flaky,verdict,runs", [
    ('flaky = ["tests.test_calc::test_flaky"]', "pass", 2),
    ("", "rejected:correctness", 1),
])
def test_i6_only_declared_flaky_failures_are_rerun(grader, tmp_path, task_image, flaky, verdict, runs):
    task, repo = bugfix_task(tmp_path, task_image, tests=FLAKY_TESTS, extra_checks=flaky)
    r = grader.grade(task, diff_for(repo, {"src/calc.py": CALC_FIXED}), "screen")
    assert r.verdict == verdict and stage(r, "visible").detail["runs"] == runs


def test_round2_m3_unstoppable_processes_reject_the_command():
    from swarm.grader import _run_reason
    from swarm.sandbox import ExecResult
    r = ExecResult(0, "", "", 0.1, unkillable=True)
    assert not r.ok and _run_reason(r) == "could not stop candidate processes"
