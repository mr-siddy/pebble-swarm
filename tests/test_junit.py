import json
import os
import subprocess
import sys

import pytest

from swarm.junit import failure_reason, rerunnable, summarize
from swarm.runner_script import read_report

REPORT = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" skipped="1" tests="5">
<testcase classname="tests.test_a" name="test_ok" time="0.001"/>
<testcase classname="tests.test_a" name="test_flaky" time="0.001"><failure message="x">boom</failure></testcase>
<testcase classname="tests.test_a" name="test_err" time="0.001"><error message="e">setup</error></testcase>
<testcase classname="tests.test_a" name="test_skip" time="0.001"><skipped message="s"/></testcase>
<testcase classname="tests.test_b" name="test_ok2" time="0.001"/>
</testsuite></testsuites>"""
COLLECTION_ERROR = b"""<testsuites><testsuite><testcase classname="" name="tests.test_x">
<error message="collection failure">ImportError</error></testcase></testsuite></testsuites>"""


def test_summarize_counts_executed_failed_and_skipped():
    s = summarize(REPORT)
    assert (s["executed"], s["failures"], s["errors"], s["skipped"]) == (4, 1, 1, 1)
    assert s["failed_ids"] == ["tests.test_a::test_flaky", "tests.test_a::test_err"]
    assert s["collection_errors"] == 0 and summarize(COLLECTION_ERROR)["collection_errors"] == 1


def test_which_modules_were_missing(tmp_path):
    """Read from a real report of pytest: in a test, in what it calls, in a fixture and in a file that cannot be loaded."""
    (tmp_path / "app.py").write_text("def f():\n    import not_there.deep\n")
    (tmp_path / "test_a.py").write_text(
        "import pytest\nfrom app import f\ndef test_in():\n    import nope\ndef test_deep():\n    f()\n"
        "@pytest.fixture\ndef x():\n    import nothing\n"
        "def test_fixture(x):\n    pass\ndef test_said():\n    assert 0, \"ModuleNotFoundError: No module named 'x'\"\n"
        "def test_other():\n    try:\n        import nope\n    except ImportError:\n        assert 0\ndef test_name():\n    from app import g\n")
    (tmp_path / "test_b.py").write_text("import gone\n")
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--continue-on-collection-errors", f"--junitxml={tmp_path}/r.xml", "."],
                   cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)}, capture_output=True)
    s = summarize((tmp_path / "r.xml").read_bytes())
    assert s["missing_modules"] == {"test_a::test_in": "nope", "test_a::test_deep": "not_there", "test_a::test_fixture": "nothing", "::test_b": "gone"}
    assert s["failed_total"] == 7 and "missing_modules" not in summarize(REPORT)


@pytest.mark.parametrize("summary,expected,reason", [
    (None, 4, "no test report"),
    ({"error": "too large"}, 4, "bad test report"),
    ({"executed": 3, "failures": 0, "errors": 0}, 4, "executed 3 tests, baseline executed 4"),
    ({"executed": 4, "failures": 2, "errors": 0}, 4, "2 failed"),
])
def test_failure_reasons(summary, expected, reason):
    assert reason in failure_reason(summary, expected)


def test_clean_report_with_baseline_count_passes():
    assert failure_reason({"executed": 4, "failures": 0, "errors": 0}, 4) is None


def test_i6_rerun_only_when_every_failure_is_flaky():
    s = summarize(REPORT)
    assert not rerunnable(s, 4, ("tests.test_a::test_flaky",))  # test_err is not flaky
    assert rerunnable(s, 4, ("tests.test_a::test_flaky", "tests.test_a::test_err"))
    assert not rerunnable(s, 5, ("tests.test_a::test_flaky", "tests.test_a::test_err"))  # count off
    assert not rerunnable(None, 4, ("x",))


def test_read_report_refuses_symlinks_and_garbage(tmp_path):
    (tmp_path / "r.xml").write_bytes(REPORT)
    (tmp_path / "link.xml").symlink_to(tmp_path / "r.xml")
    (tmp_path / "bad.xml").write_bytes(b"<not xml")
    assert read_report(str(tmp_path / "r.xml"))["executed"] == 4
    assert "error" in read_report(str(tmp_path / "link.xml"))
    assert "error" in read_report(str(tmp_path / "bad.xml"))
    assert read_report(str(tmp_path / "missing.xml")) is None


def test_runner_source_is_self_contained_under_isolated_mode(tmp_path):
    """The sandbox runs junit.py + runner_script.py with `python3 -I -c`: no swarm imports."""
    from swarm.sandbox import _RUNNER
    if os.getuid() == 0:
        pytest.skip("kill op on own uid")
    out = subprocess.run([sys.executable, "-I", "-c", _RUNNER, json.dumps({"op": "kill", "uid": 0})],
                         capture_output=True, text=True, cwd=tmp_path)
    assert "refusing to kill uid 0" in out.stderr and "ImportError" not in out.stderr


def test_round2_m1_failed_ids_are_truncated_and_capped():
    cases = "".join(f'<testcase classname="c{i}" name="{"x" * 1000}"><failure/></testcase>' for i in range(40))
    s = summarize(f"<testsuites><testsuite>{cases}</testsuite></testsuites>".encode())
    assert s["failed_total"] == 40 and all(len(i.encode()) <= 200 for i in s["failed_ids"])
    assert sum(len(i.encode()) for i in s["failed_ids"]) <= 8 * 1024
    assert not rerunnable(s, 40, tuple(s["failed_ids"]))  # truncated list never qualifies
