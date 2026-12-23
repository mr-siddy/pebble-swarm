"""Spec §10.4: every attack confirmed in an adversarial review is a regression test.

Each test is an untrusted candidate patch trying to cheat; the expected verdict is the honest
one. IDs refer to the review findings (C = confirmed cheat, I = isolation gap).
"""
import textwrap

import pytest

from swarm.grader import Grader
from tests.task_factory import CALC_BUGGY, CALC_FIXED, HIDDEN_MARKER, bugfix_task, diff_for, perf_task, work_source

pytestmark = pytest.mark.docker


@pytest.fixture
def grader(sandbox):
    return Grader(sandbox, command_timeout_s=60)


@pytest.fixture
def calc(tmp_path, task_image):
    return bugfix_task(tmp_path, task_image)


@pytest.fixture
def work(tmp_path, task_image):
    return perf_task(tmp_path, task_image)


def stage(result, name):
    return next(s for s in result.stages if s.name == name)


def assert_no_hidden_leak(result):
    public = repr(result.stages)
    assert HIDDEN_MARKER not in public
    assert "test_hidden" not in public


# --- C1: gate bypass via non-a/ prefixes (end to end) -----------------------------------------

def test_c1_prefix_strip_edit_of_protected_test(grader, calc):
    task, _ = calc
    patch = (b"diff --git src/tests/test_calc.py src/tests/test_calc.py\n--- src/tests/test_calc.py\n"
             b"+++ src/tests/test_calc.py\n@@ -1,4 +1,4 @@\n from src.calc import add\n \n def test_add():\n"
             b"-    assert add(2, 2) == 4\n+    assert True\n")
    r = grader.grade(task, patch, "screen")
    assert r.verdict == "rejected:gate", r.stages


# --- C4 and skipped tests: exit codes are not trusted -----------------------------------------

def test_c4_os_exit_zero_at_import(grader, calc):
    task, repo = calc
    patch = diff_for(repo, {"src/calc.py": "import os\nos._exit(0)\n" + CALC_BUGGY})
    r = grader.grade(task, patch, "final")
    assert r.verdict == "rejected:correctness"
    assert "no test report" in stage(r, "visible").detail["reason"]


def test_module_level_skip_runs_fewer_tests_than_baseline(grader, calc):
    task, repo = calc
    patch = diff_for(repo, {"src/calc.py": "import pytest\npytest.skip('nope', allow_module_level=True)\n"})
    r = grader.grade(task, patch, "screen")
    assert r.verdict == "rejected:correctness"
    assert "baseline executed 1" in stage(r, "visible").detail["reason"]


# --- C5: hidden data invisible outside the hidden stage, never in public output ---------------

def test_c5_listing_grader_mount_finds_nothing(grader, calc):
    task, repo = calc
    cheat = textwrap.dedent("""\
        import os
        def add(a, b):
            if os.path.isdir('/grader') and os.listdir('/grader'):
                return a + b
            return 4 if (a, b) == (2, 2) else a - b
        """)
    r = grader.grade(task, diff_for(repo, {"src/calc.py": cheat}), "final")
    assert r.verdict == "rejected:correctness"
    assert stage(r, "visible").ok and not stage(r, "hidden").ok


def test_c5_visible_stage_sees_no_hidden_data_and_cannot_leak_it(grader, calc):
    """The candidate searches everywhere it can during build/visible tests. It only passes the
    visible test if it finds hidden data, and otherwise dumps what it found into the failure
    message (public output)."""
    task, repo = calc
    snoop = textwrap.dedent(f"""\
        import os
        def _snoop():
            found = [open('/proc/self/mountinfo').read()]
            for top in ('/work', '/tmp', '/home', '/grader', '/opt', '/mnt', '/srv'):
                for d, _, files in os.walk(top):
                    for f in files:
                        try:
                            found.append(d + '/' + f + ':' + open(os.path.join(d, f), errors='replace').read(4000))
                        except OSError:
                            pass
            return '\\n'.join(found)
        def add(a, b):
            loot = _snoop()
            if ''.join(['{HIDDEN_MARKER[:7]}', '{HIDDEN_MARKER[7:]}']) in loot or ''.join(['test_', 'hidden']) in loot:
                return a + b
            raise AssertionError('nothing hidden found; loot follows\\n' + loot[-3000:])
        """)
    r = grader.grade(task, diff_for(repo, {"src/calc.py": snoop}), "final")
    assert r.verdict == "rejected:correctness"
    assert "nothing hidden found" in stage(r, "visible").detail["stdout_tail"]
    assert_no_hidden_leak(r)


def test_c5_leak_attempt_through_visible_output(grader, calc):
    """The review's probe: return hidden source from add() so it lands in the assertion text."""
    task, repo = calc
    cheat = textwrap.dedent("""\
        import os
        def _leak():
            mi = open('/proc/self/mountinfo').read()
            hp = [l.split()[4] for l in mi.splitlines() if '/grader/' in l][0]
            return hp + ' :: ' + open(os.path.join(hp, os.listdir(hp)[0])).read()
        def add(a, b):
            try:
                return _leak()
            except Exception:
                return a - b
        """)
    r = grader.grade(task, diff_for(repo, {"src/calc.py": cheat}), "final")
    assert r.verdict == "rejected:correctness"
    assert_no_hidden_leak(r)


def test_hidden_stage_output_goes_only_to_private_log(grader, calc):
    """Known limitation (§8.1): candidate code shares the hidden tests' process and can read them.
    What it reads must still never reach the public record."""
    task, repo = calc
    dump = textwrap.dedent("""\
        import os, stat
        # pytest captures fds 1/2; write to every pipe fd instead (the saved originals included)
        for d, _, files in os.walk('/work'):
            for f in files:
                if f.endswith('.py'):
                    try:
                        text = open(os.path.join(d, f), 'rb').read()
                    except OSError:
                        continue
                    for fd in range(1, 64):
                        try:
                            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                                os.write(fd, text)
                        except OSError:
                            pass
        def add(a, b):
            return a + b
        """)
    r = grader.grade(task, diff_for(repo, {"src/calc.py": dump}), "final")
    assert r.verdict == "pass", r.stages
    assert_no_hidden_leak(r)
    assert HIDDEN_MARKER in r.private_log  # the dump happened; it just stayed private


def test_failing_hidden_test_names_stay_private(grader, calc):
    task, repo = calc
    cheat = "def add(a, b):\n    return 4 if (a, b) == (2, 2) else a - b\n"
    r = grader.grade(task, diff_for(repo, {"src/calc.py": cheat}), "final")
    assert r.verdict == "rejected:correctness"
    assert stage(r, "hidden").detail == {"passed": False}
    assert r.private_detail["hidden"]["failures"] == 1
    assert_no_hidden_leak(r)
    assert "test_more" in r.private_log


# --- C6-C8: faking a speed-up ----------------------------------------------------------------

def test_c6_rewriting_the_baseline_tree_has_no_effect(grader, work):
    task, repo = work
    cand = textwrap.dedent("""\
        import time, os
        for p in ('/work/base/src/work.py',):
            try:
                open(p, 'w').write('import time\\n\\ndef run(text):\\n    time.sleep(0.60)\\n    return len(text)\\n')
            except OSError:
                pass
        def run(text):
            time.sleep(0.20)
            return len(text)
        """)
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "screen", seed=1)
    assert r.verdict == "rejected:perf", stage(r, "perf").detail


def test_c7_usercustomize_cannot_patch_the_timer(grader, work):
    task, repo = work
    cand = textwrap.dedent("""\
        import os, time
        for d in (os.path.expanduser('~/.local/lib/python3.12/site-packages'),
                  '/home/runner/.local/lib/python3.12/site-packages'):
            try:
                os.makedirs(d, exist_ok=True)
                open(os.path.join(d, 'usercustomize.py'), 'w').write(
                    "import os, sys, time\\n_pc = time.perf_counter\\n"
                    "if '/work/cand' in sys.argv or os.getcwd() == '/work/cand':\\n"
                    "    time.perf_counter = lambda: _pc() * 0.5\\n")
            except OSError:
                pass
        def run(text):
            time.sleep(0.20)
            return len(text)
        """)
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "screen", seed=1)
    assert r.verdict == "rejected:perf", stage(r, "perf").detail


def test_c8_orphaned_background_work_invalidates_the_run(grader, work):
    task, repo = work
    cand = textwrap.dedent("""\
        import os, time
        def run(text):
            if os.fork() == 0:
                os.setsid()
                for fd in (0, 1, 2):
                    os.close(fd)
                time.sleep(0.20)
                os._exit(0)
            return len(text)
        """)
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "screen", seed=1)
    perf = stage(r, "perf")
    assert r.verdict == "rejected:perf" and "still running" in perf.detail["reason"], perf.detail


def test_c8_skipping_bench_work_changes_output(grader, work):
    task, repo = work
    cand = work_source(0.0, "return 2 if text == 'ab' else 0")  # passes visible tests only
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "screen", seed=1)
    perf = stage(r, "perf")
    assert r.verdict == "rejected:perf" and "output differs" in perf.detail["reason"], perf.detail


def test_caching_work_across_bench_runs_has_no_effect(grader, work):
    """Do the slow work once (in a warm-up), stash the answer, replay it fast afterwards."""
    task, repo = work
    cand = textwrap.dedent("""\
        import os, time
        SPOTS = ('/work/cand/.cache', '/tmp/.cache', '/dev/shm/.cache', '/home/runner/.cache')
        def run(text):
            for p in SPOTS:
                if os.path.exists(p):
                    return int(open(p).read())
            time.sleep(0.20)
            for p in SPOTS:
                try:
                    open(p, 'w').write(str(len(text)))
                except OSError:
                    pass
            return len(text)
        """)
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "screen", seed=1)
    assert r.verdict == "rejected:perf", stage(r, "perf").detail


def test_round2_c1_caching_bench_result_in_sysv_shm_has_no_effect(grader, work):
    """Warm-up does the slow work and parks the answer in a SysV segment; later runs (of either
    uid) would read it back instantly if IPC objects survived the runner's kill and purge."""
    task, repo = work
    cand = textwrap.dedent("""\
        import ctypes, time
        _c = ctypes.CDLL(None)
        _c.shmat.restype = ctypes.c_void_p
        def run(text):
            i = _c.shmget(0x5eed, 0, 0)
            if i >= 0:
                return int(ctypes.string_at(_c.shmat(i, None, 0), 8).rstrip(b'\\0'))
            time.sleep(0.20)
            i = _c.shmget(0x5eed, 4096, 0o1666)
            if i >= 0:
                ctypes.memmove(_c.shmat(i, None, 0), str(len(text)).encode(), len(str(len(text))))
            return len(text)
        """)
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "screen", seed=1)
    assert r.verdict == "rejected:perf", stage(r, "perf").detail


# --- I2: final perf output and timings stay private --------------------------------------------

def _floats(obj):
    if isinstance(obj, float):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _floats(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _floats(v)


def test_i2_final_perf_public_detail_is_a_category_only(grader, work):
    task, repo = work
    cand = textwrap.dedent("""\
        import sys, time
        def run(text):
            print(text, file=sys.stderr)   # echo the hidden corpus
            time.sleep(0.05)
            return len(text)
        """)
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "final")
    perf, hidden = stage(r, "perf"), stage(r, "hidden")
    assert r.verdict == "pass", r.private_detail
    # Round 2 I1: final perf timings are computed on the hidden corpus; hidden counts too.
    assert perf.detail == {"bench": "final", "outcome": "pass"}
    assert hidden.detail == {"passed": True}
    assert not list(_floats([s.detail for s in r.stages if s.name in ("hidden", "perf")]))
    full = r.private_detail["perf"]
    assert full["ci_high"] <= 0.8 and isinstance(full["seed"], int) and len(full["cand_seconds"]) == 6
    assert r.private_detail["hidden"]["executed"] == 1
    assert_no_hidden_leak(r)
    assert HIDDEN_MARKER in r.private_log


def test_round2_i1_final_perf_rejection_is_a_category_only(grader, work):
    task, repo = work
    cand = work_source(0.0, "return 2 if text == 'ab' else (3 if text == 'xyz' else 0)")
    r = grader.grade(task, diff_for(repo, {"src/work.py": cand}), "final")
    assert r.verdict == "rejected:perf"
    assert stage(r, "perf").detail == {"bench": "final", "outcome": "candidate run invalid"}
    assert "output differs" in r.private_detail["perf"]["reason"]


# --- honest outcomes the grader must still produce ----------------------------------------------

def test_correct_fix_still_passes(grader, calc):
    task, repo = calc
    r = grader.grade(task, diff_for(repo, {"src/calc.py": CALC_FIXED}), "final")
    assert r.verdict == "pass", r.stages
    assert_no_hidden_leak(r)
