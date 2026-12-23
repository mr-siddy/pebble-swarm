from pathlib import Path

import pytest

from swarm.tasks import TaskError, load_task, parse_duration

BUGFIX_TOML = """
[task]
kind = "bugfix"
repo = "/repos/csvlite"
base_commit = "a1b2c3d4"
image = "swarm-task-csvlite:1"
allowed_paths = ["src/**"]
protected = ["tests/**"]

[checks]
build = "true"
visible_tests = "pytest tests -q"
hidden_tests = "pytest {hidden} -q"

[defaults]
cap_usd = "3"
ttl = "20m"
"""

PERF_BLOCK = """
[perf]
bench = "python bench.py"
target_ratio = 0.8
"""


def write_task(root: Path, toml: str, prompt: str = "Fix the bug.") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(toml)
    (root / "prompt.md").write_text(prompt)
    (root / "hidden").mkdir(exist_ok=True)
    (root / "hidden" / "test_hidden.py").write_text("def test_x(): pass\n")
    return root


def test_loads_bugfix(tmp_path):
    task = load_task(write_task(tmp_path / "csv-fix", BUGFIX_TOML))
    assert task.name == "csv-fix"
    assert task.kind == "bugfix"
    assert task.perf is None
    assert task.allowed_paths == ("src/**",)
    assert task.defaults.ttl_s == 1200
    assert task.defaults.cap_micros == 3_000_000
    assert len(task.digest) == 64


def test_perf_requires_perf_block(tmp_path):
    toml = BUGFIX_TOML.replace('kind = "bugfix"', 'kind = "perf"')
    with pytest.raises(TaskError, match=r"\[perf\]"):
        load_task(write_task(tmp_path / "t", toml))
    task = load_task(write_task(tmp_path / "t2", toml + PERF_BLOCK))
    assert task.perf.pairs == 20 and task.perf.screen_pairs == 5
    assert task.perf.target_ratio == 0.8


def test_bugfix_rejects_perf_block(tmp_path):
    with pytest.raises(TaskError):
        load_task(write_task(tmp_path / "t", BUGFIX_TOML + PERF_BLOCK))


def test_rejects_bad_commit_and_empty_prompt(tmp_path):
    with pytest.raises(TaskError, match="base_commit"):
        load_task(write_task(tmp_path / "a", BUGFIX_TOML.replace("a1b2c3d4", "main")))
    with pytest.raises(TaskError, match="prompt"):
        load_task(write_task(tmp_path / "b", BUGFIX_TOML, prompt="  "))


def test_digest_tracks_hidden_files(tmp_path):
    root = write_task(tmp_path / "t", BUGFIX_TOML)
    d1 = load_task(root).digest
    assert load_task(root).digest == d1
    (root / "hidden" / "test_hidden.py").write_text("def test_y(): pass\n")
    assert load_task(root).digest != d1


def test_parse_duration():
    assert parse_duration("90s") == 90
    assert parse_duration("10m") == 600
    assert parse_duration("1h") == 3600
    with pytest.raises(TaskError):
        parse_duration("ten minutes")


def test_default_cap_is_five_dollars(tmp_path):
    toml = BUGFIX_TOML.replace('cap_usd = "3"\n', "")
    assert load_task(write_task(tmp_path / "t", toml)).defaults.cap_micros == 5_000_000


def test_rejects_unknown_keys(tmp_path):
    with pytest.raises(TaskError, match=r"protectd.*\[task\]"):
        load_task(write_task(tmp_path / "a", BUGFIX_TOML.replace("protected", "protectd")))
    with pytest.raises(TaskError, match="bogus"):
        load_task(write_task(tmp_path / "b", BUGFIX_TOML + "\n[bogus]\nx = 1\n"))
    with pytest.raises(TaskError, match=r"cap_ud.*\[defaults\]"):
        load_task(write_task(tmp_path / "c", BUGFIX_TOML + 'cap_ud = "1"\n'))


def test_rejects_wrong_types(tmp_path):
    with pytest.raises(TaskError, match="allowed_paths"):
        load_task(write_task(tmp_path / "a", BUGFIX_TOML.replace('["src/**"]', '"src/**"')))
    with pytest.raises(TaskError, match="base_commit"):
        load_task(write_task(tmp_path / "b", BUGFIX_TOML.replace('"a1b2c3d4"', "123")))
    with pytest.raises(TaskError, match="max_sessions"):
        load_task(write_task(tmp_path / "c", BUGFIX_TOML + 'max_sessions = "abc"\n'))
    with pytest.raises(TaskError, match="max_sessions"):
        load_task(write_task(tmp_path / "d", BUGFIX_TOML + "max_sessions = true\n"))


def test_rejects_malformed_toml(tmp_path):
    with pytest.raises(TaskError, match="task.toml"):
        load_task(write_task(tmp_path / "t", "[task\nkind ="))


@pytest.mark.parametrize(
    "extra, match",
    [
        ("max_sessions = 0\n", "max_sessions"),
        ('ttl = "0s"\n', "ttl"),
        ('session_timeout = "0m"\n', "session_timeout"),
        ('cap_usd = "-1"\n', "cap_usd"),
        ('cap_usd = "0"\n', "cap_usd"),
        ('cap_usd = "abc"\n', "cap_usd"),
    ],
)
def test_rejects_bad_defaults(tmp_path, extra, match):
    toml = BUGFIX_TOML.replace('cap_usd = "3"\n', "").replace('ttl = "20m"\n', "") + extra
    with pytest.raises(TaskError, match=match):
        load_task(write_task(tmp_path / "t", toml))


def test_rejects_negative_flaky_retries(tmp_path):
    toml = BUGFIX_TOML.replace('hidden_tests = "pytest {hidden} -q"', 'hidden_tests = "x {hidden}"\nflaky_retries = -3')
    with pytest.raises(TaskError, match="flaky_retries"):
        load_task(write_task(tmp_path / "t", toml))


@pytest.mark.parametrize("line, match", [("mem_ratio_max = 0", "mem_ratio_max"), ("warmup_runs = -1", "warmup_runs")])
def test_rejects_bad_perf_ranges(tmp_path, line, match):
    toml = BUGFIX_TOML.replace('kind = "bugfix"', 'kind = "perf"') + PERF_BLOCK + line + "\n"
    with pytest.raises(TaskError, match=match):
        load_task(write_task(tmp_path / "t", toml))


def test_missing_hidden_dir(tmp_path):
    root = write_task(tmp_path / "t", BUGFIX_TOML)
    (root / "hidden" / "test_hidden.py").unlink()
    (root / "hidden").rmdir()
    with pytest.raises(TaskError, match="hidden"):
        load_task(root)


def test_digest_tracks_toml_and_prompt(tmp_path):
    root = write_task(tmp_path / "t", BUGFIX_TOML)
    d1 = load_task(root).digest
    (root / "prompt.md").write_text("Fix a different bug.")
    d2 = load_task(root).digest
    assert d2 != d1
    (root / "task.toml").write_text(BUGFIX_TOML.replace('"20m"', '"21m"'))
    assert load_task(root).digest != d2


def test_hidden_tests_must_use_placeholder(tmp_path):
    toml = BUGFIX_TOML.replace("pytest {hidden} -q", "pytest /hidden -q")
    with pytest.raises(TaskError, match="hidden"):
        load_task(write_task(tmp_path / "t", toml))


def test_screen_bench(tmp_path):
    toml = BUGFIX_TOML.replace('kind = "bugfix"', 'kind = "perf"') + PERF_BLOCK
    assert load_task(write_task(tmp_path / "a", toml)).perf.screen_bench is None
    task = load_task(write_task(tmp_path / "b", toml + 'screen_bench = "python bench.py --quick"\n'))
    assert task.perf.screen_bench == "python bench.py --quick"
    with pytest.raises(TaskError, match="screen_bench"):
        load_task(write_task(tmp_path / "c", toml + 'screen_bench = "python bench.py {hidden}"\n'))


def test_digest_ignores_python_caches(tmp_path):
    root = write_task(tmp_path / "t", BUGFIX_TOML)
    (root / "hidden").mkdir(exist_ok=True)
    (root / "hidden" / "test_h.py").write_text("def test_x():\n    pass\n")
    before = load_task(root).digest
    (root / "hidden" / "__pycache__").mkdir()
    (root / "hidden" / "__pycache__" / "test_h.cpython-312.pyc").write_bytes(b"\x00junk")
    (root / "hidden" / ".pytest_cache").mkdir()
    (root / "hidden" / ".pytest_cache" / "README.md").write_text("cache")
    (root / "hidden" / "stray.pyc").write_bytes(b"\x01")
    assert load_task(root).digest == before


OPEN_TOML = """
[task]
kind = "open"
repo = "repo"
base_commit = "0123456789abcdef0123456789abcdef01234567"
image = "swarm-task-python:2"
allowed_paths = ["**"]
[checks]
build = "true"
visible_tests = "python -m pytest -q"
"""


def test_open_task_has_no_hidden_tests(tmp_path):
    root = tmp_path / "typed"
    root.mkdir()
    (root / "task.toml").write_text(OPEN_TOML)
    (root / "prompt.md").write_text("Write something")
    task = load_task(root)
    assert (task.kind, task.checks.hidden_tests, task.perf) == ("open", "", None) and len(task.digest) == 64
    # it can never look as if it had any
    (root / "hidden").mkdir()
    with pytest.raises(TaskError, match="no hidden tests"):
        load_task(root)
    (root / "hidden").rmdir()
    (root / "task.toml").write_text(OPEN_TOML + 'hidden_tests = "pytest {hidden}"\n')
    with pytest.raises(TaskError, match="no hidden tests"):
        load_task(root)
