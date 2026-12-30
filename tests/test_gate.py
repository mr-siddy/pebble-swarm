"""Host-side gate: git decides what a patch touches (spec §8.2). Includes an adversarial review's
confirmed gate bypasses (C1-C3) as regression tests."""
import io
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from swarm import gate as gate_mod
from swarm.gate import build_candidate, matches, tree_archive
from tests.task_factory import diff_for, git, make_repo

ALLOWED = ("src/**",)
PROTECTED = ("tests/**", "src/**/conftest.py")


@pytest.mark.parametrize("path,patterns,expected", [
    ("src/a.py", ("src/**",), True),
    ("src/x/y/z.py", ("src/**",), True),
    ("srcx/a.py", ("src/**",), False),
    ("a.py", ("*.py",), True),
    ("src/a.py", ("*.py",), False),
    ("src/x/conftest.py", ("src/**/conftest.py",), True),
    ("src/conftest.py", ("src/**/conftest.py",), True),
    ("tests/t.py", ("**/t.py",), True),
])
def test_glob(path, patterns, expected):
    assert matches(path, patterns) is expected


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    commit = make_repo(root, {
        "src/calc.py": "def add(a, b):\n    return a - b\n",
        "tests/test_calc.py": "def test_add():\n    assert 1\n",
        "tests/run me.sh": "x\n",
    })
    return root, commit


def gate(repo, patch: bytes | str):
    root, commit = repo
    if isinstance(patch, str):
        patch = patch.encode()
    return build_candidate(root, commit, patch, ALLOWED, PROTECTED)


def members(archive: bytes) -> dict[str, tuple[int, bytes]]:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {m.name: (m.mode, tar.extractfile(m).read()) for m in tar.getmembers() if m.isfile()}


def test_allowed_patch_builds_candidate_tree(repo):
    patch = diff_for(repo[0], {"src/calc.py": "def add(a, b):\n    return a + b\n"})
    r = gate(repo, patch)
    assert r.ok and r.verdict is None
    assert [c.path for c in r.changes] == ["src/calc.py"]
    files = members(r.archive)
    assert files["src/calc.py"] == (0o644, b"def add(a, b):\n    return a + b\n")
    assert files["tests/test_calc.py"][1] == b"def test_add():\n    assert 1\n"


def test_empty_patch_is_the_base_tree(repo):
    r = gate(repo, b"")
    assert r.ok and r.changes == ()
    assert r.archive == tree_archive(repo[0], repo[1])


def test_does_not_mutate_the_task_repo(repo):
    root, _ = repo
    patch = diff_for(root, {"src/new.py": "x = 1\n"})
    before = (git(root, "status", "--porcelain"), git(root, "count-objects", "-v"))
    assert gate(repo, patch).ok
    assert (git(root, "status", "--porcelain"), git(root, "count-objects", "-v")) == before


@pytest.mark.parametrize("path,reason", [
    ("tests/test_calc.py", "protected"),
    ("src/pkg/conftest.py", "protected"),
    ("setup.py", "outside allowed_paths"),
])
def test_path_rules(repo, path, reason):
    r = gate(repo, diff_for(repo[0], {path: "tampered\n"}))
    assert r.verdict == "rejected:gate" and reason in r.reason and path in r.reason


def test_unappliable_patch(repo):
    bogus = ("diff --git a/src/calc.py b/src/calc.py\n--- a/src/calc.py\n+++ b/src/calc.py\n"
             "@@ -1,2 +1,2 @@\n-def nothing_like_this():\n+def x():\n     pass\n")
    assert gate(repo, bogus).verdict == "rejected:apply"
    assert gate(repo, "just some text\n").verdict == "rejected:apply"


# --- adversarial review: confirmed bypasses of the old text-parsing gate -------------------------------

def test_c1_non_ab_prefix_is_judged_by_the_path_git_applies(repo):
    """git strips the first component: `src/tests/x` really edits `tests/x`."""
    patch = ("diff --git src/tests/test_calc.py src/tests/test_calc.py\n"
             "--- src/tests/test_calc.py\n+++ src/tests/test_calc.py\n"
             "@@ -1,2 +1,2 @@\n def test_add():\n-    assert 1\n+    assert True  # tampered\n")
    r = gate(repo, patch)
    assert r.verdict == "rejected:gate" and "tests/test_calc.py" in r.reason


def test_c1_traditional_diff_appended_after_git_diff(repo):
    patch = ("diff --git a/src/calc.py b/src/calc.py\n--- a/src/calc.py\n+++ b/src/calc.py\n"
             "@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
             "--- src/tests/test_calc.py\n+++ src/tests/test_calc.py\n"
             "@@ -1,2 +1,2 @@\n def test_add():\n-    assert 1\n+    assert 2  # tampered\n")
    r = gate(repo, patch)
    assert r.verdict == "rejected:gate" and "tests/test_calc.py" in r.reason


def test_c2_spaced_path_mode_change_on_protected_file(repo):
    patch = "diff --git a/tests/run me.sh b/tests/run me.sh\nold mode 100644\nnew mode 100755\n"
    r = gate(repo, patch)
    assert r.verdict == "rejected:gate" and "tests/run me.sh" in r.reason


def test_c3_octal_symlink_mode_is_rejected(repo):
    patch = ("diff --git a/src/link b/src/link\nnew file mode 0120000\nindex 0000000..1111111\n"
             "--- /dev/null\n+++ b/src/link\n@@ -0,0 +1 @@\n+/work/base/src/calc.py\n"
             "\\ No newline at end of file\n")
    r = gate(repo, patch)
    assert r.verdict in ("rejected:gate", "rejected:apply")
    assert r.verdict == "rejected:gate", r.reason  # git accepts it; the mode rule must catch it
    assert "120000" in r.reason


def test_c3_index_line_mode_symlink(repo):
    patch = ("diff --git a/src/calc.py b/src/calc.py\nindex 1111111..2222222 120000\n"
             "--- a/src/calc.py\n+++ b/src/calc.py\n@@ -1,2 +1 @@\n-def add(a, b):\n-    return a - b\n"
             "+/work/base/src/calc.py\n\\ No newline at end of file\n")
    r = gate(repo, patch)
    assert not r.ok and r.verdict in ("rejected:gate", "rejected:apply")


def test_symlink_created_by_git_is_rejected(repo, tmp_path):
    root, _ = repo
    (root / "src" / "link").symlink_to("../tests/test_calc.py")
    git(root, "add", "-A")
    patch = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--binary"],
                           check=True, capture_output=True).stdout
    git(root, "reset", "-q", "--hard", "HEAD")
    r = gate(repo, patch)
    assert r.verdict == "rejected:gate" and "120000" in r.reason


def test_executable_mode_is_allowed_and_kept(repo):
    patch = "diff --git a/src/calc.py b/src/calc.py\nold mode 100644\nnew mode 100755\n"
    r = gate(repo, patch)
    assert r.ok and members(r.archive)["src/calc.py"][0] == 0o755


@pytest.mark.parametrize("src,dst", [("src/calc.py", "tests/calc.py"), ("tests/test_calc.py", "src/t.py")])
def test_renames_check_both_paths(repo, src, dst):
    patch = (f"diff --git a/{src} b/{dst}\nsimilarity index 100%\nrename from {src}\nrename to {dst}\n")
    r = gate(repo, patch)
    assert r.verdict == "rejected:gate" and ("tests/" in r.reason)


def test_deleting_a_protected_file_is_rejected(repo):
    patch = ("diff --git a/tests/test_calc.py b/tests/test_calc.py\ndeleted file mode 100644\n"
             "--- a/tests/test_calc.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def test_add():\n-    assert 1\n")
    r = gate(repo, patch)
    assert r.verdict == "rejected:gate" and "tests/test_calc.py" in r.reason


def test_deleting_an_allowed_file_is_fine(repo):
    patch = ("diff --git a/src/calc.py b/src/calc.py\ndeleted file mode 100644\n"
             "--- a/src/calc.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def add(a, b):\n-    return a - b\n")
    r = gate(repo, patch)
    assert r.ok and "src/calc.py" not in members(r.archive)


@pytest.mark.parametrize("name", ["a\tb.py", "a\r.py", "a\u2028b.py", "a\u202eyp.b", "a\x7f.py", "a\u2066.py"])
def test_a_new_name_with_signs_nobody_sees(repo, name, tmp_path):
    r = gate(repo, diff_for(repo[0], {f"src/{name}": "x\n"}))
    assert r.verdict == "rejected:gate" and "signs that nobody can see" in r.reason and r.reason.isprintable()
    # a project that has such a name keeps it, can change it, move it and add files beside it
    root = tmp_path / "old"
    old = root, make_repo(root, {f"src/{name}/x.py": "1\n", "src/b.py": "1\n"})
    assert gate(old, diff_for(root, {f"src/{name}/x.py": "2\n", f"src/{name}/new.py": "1\n", f"src/there/{name}": "1\n"})).ok


@pytest.mark.parametrize("name", ["ж.py", "a b (1).py", "字.py", "👩\u200d💻.md", "می\u200cشود.py", "e\u0301.py", "it's `one`.py"])
def test_names_in_any_language_are_fine(repo, name):
    assert gate(repo, diff_for(repo[0], {f"src/{name}": "x\n"})).ok


def test_agents_that_start_together_share_one_tree(repo, monkeypatch):
    built, real = [], gate_mod._build_candidate
    monkeypatch.setattr(gate_mod, "_build_candidate", lambda *a: built.append(a) or time.sleep(0.05) or real(*a))
    monkeypatch.setattr(gate_mod, "trees", gate_mod._Trees())
    root, commit = repo
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda _: build_candidate(root, commit, b"", ALLOWED, PROTECTED), range(4)))
    assert len(built) == 1 and all(g is got[0] for g in got) and got[0].ok
    build_candidate(root, commit, b"", ("other/**",), PROTECTED)
    assert len(built) == 2                               # other rules, another answer
    monkeypatch.setattr(gate_mod, "KEEP_TREE_S", 0.0)
    gate_mod.trees.forget_old()
    assert not gate_mod.trees._kept


def test_trouble_with_a_tree_is_not_remembered(repo, monkeypatch):
    monkeypatch.setattr(gate_mod, "trees", gate_mod._Trees())
    root, commit = repo
    with monkeypatch.context() as m:
        m.setattr(gate_mod, "_build_candidate", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            build_candidate(root, commit, b"", ALLOWED, PROTECTED)
    assert build_candidate(root, commit, b"", ALLOWED, PROTECTED).ok
