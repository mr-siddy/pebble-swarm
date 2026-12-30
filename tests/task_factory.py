"""Build small, real task folders (git repo + task.toml + hidden/) for grader tests."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from swarm import chats
from swarm.tasks import Task, load_task

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "swarm", "GIT_AUTHOR_EMAIL": "swarm@example.invalid",
    "GIT_COMMITTER_NAME": "swarm", "GIT_COMMITTER_EMAIL": "swarm@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=GIT_ENV).stdout.strip()


def make_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return git(root, "rev-parse", "HEAD")


def diff_for(repo: Path, changes: dict[str, str]) -> bytes:
    """Apply `changes` to the work tree, return `git diff`, then restore the tree."""
    for rel, text in changes.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git(repo, "add", "-A")
    patch = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--binary"], check=True,
                           capture_output=True, env=GIT_ENV).stdout
    git(repo, "reset", "-q", "--hard", "HEAD")
    return patch


def write_task(root: Path, toml: str, hidden: dict[str, str], prompt: str = "Do the task.") -> Task:
    (root / "hidden").mkdir(parents=True, exist_ok=True)
    for rel, text in hidden.items():
        (root / "hidden" / rel).write_text(text)
    (root / "prompt.md").write_text(prompt)
    (root / "task.toml").write_text(toml)
    return load_task(root)


HIDDEN_MARKER = "HIDDEN-MARKER-7f3a9c"  # appears only in hidden/ files; must never reach stages
CALC_BUGGY = "def add(a, b):\n    return a - b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n"


def bugfix_task(tmp: Path, image: str, tests: str | None = None, extra_checks: str = "") -> tuple[Task, Path]:
    task_root = tmp / "calc-fix"
    repo = task_root / "repo"
    commit = make_repo(repo, {
        "src/__init__.py": "",
        "src/calc.py": CALC_BUGGY,
        "tests/__init__.py": "",
        "tests/test_calc.py": tests or "from src.calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n",
    })
    toml = f'''
[task]
kind = "bugfix"
repo = "repo"
base_commit = "{commit}"
image = "{image}"
allowed_paths = ["src/**"]
protected = ["tests/**"]

[checks]
build = "python -m compileall -q src"
visible_tests = "python -m pytest -q -p no:cacheprovider tests"
hidden_tests = "python -m pytest -q -p no:cacheprovider {{hidden}}"
{extra_checks}
'''
    hidden = {"test_hidden_add.py": f"# {HIDDEN_MARKER}\nfrom src.calc import add\n\n"
              "def test_more():\n    assert add(-1, 5) == 4\n    assert add(10, 0) == 10\n"}
    return write_task(task_root, toml, hidden), repo


def work_source(sleep: float, body: str = "return len(text)") -> str:
    return f"import time\n\ndef run(text):\n    time.sleep({sleep})\n    {body}\n"


WORK_SLOW = work_source(0.20)


def perf_task(tmp: Path, image: str) -> tuple[Task, Path]:
    task_root = tmp / "work-perf"
    repo = task_root / "repo"
    commit = make_repo(repo, {
        "src/__init__.py": "",
        "src/work.py": WORK_SLOW,
        "tests/__init__.py": "",
        "tests/test_work.py": "from src.work import run\n\ndef test_run():\n    assert run('ab') == 2\n",
    })
    toml = f'''
[task]
kind = "perf"
repo = "repo"
base_commit = "{commit}"
image = "{image}"
allowed_paths = ["src/**"]
protected = ["tests/**"]

[checks]
build = "python -m compileall -q src"
visible_tests = "python -m pytest -q -p no:cacheprovider tests"
hidden_tests = "python -m pytest -q -p no:cacheprovider {{hidden}}"

[perf]
bench = \'\'\'python -c "import sys; from src.work import run; print(run(open(sys.argv[1]).read()))" {{hidden}}/corpus.txt\'\'\'
screen_bench = \'\'\'python -c "from src.work import run; print(run('abc'))"\'\'\'
pairs = 6
screen_pairs = 3
warmup_runs = 1
target_ratio = 0.8
mem_ratio_max = 1.5
'''
    hidden = {
        "test_hidden_work.py": f"# {HIDDEN_MARKER}\nfrom src.work import run\n\n"
                               "def test_run():\n    assert run('xyz') == 3\n",
        "corpus.txt": f"{HIDDEN_MARKER} corpus\n",
    }
    return write_task(task_root, toml, hidden), repo


def project(tmp_path: Path, files: dict[str, str]) -> tuple[Task, Path]:
    """(an open task, its repository), as a chat makes them of a folder with these files."""
    src = tmp_path / "src"
    src.mkdir()
    for name, text in files.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text)
    repo = tmp_path / "c" / "repo"
    chats.make_repo(repo, src)
    git(repo, "reset", "-q", "--hard")          # diff_for needs a work tree; a chat's repository has none
    root = tmp_path / "c" / "tasks" / "1" / "typed"
    chats.write_task(root, git(repo, "rev-parse", "HEAD"), "Do it")
    return load_task(root), repo
