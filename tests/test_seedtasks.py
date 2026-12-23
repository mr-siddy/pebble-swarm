"""Seed calibration tasks (spec §10.6): they load, materialize deterministically and grade as
calibrated — the buggy/slow baseline does not pass, the reference solution does."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from swarm.seedtasks import SeedTaskError, materialize, materialize_all, source_commit
from swarm.tasks import load_task

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "tasks"
SOLUTIONS = Path(__file__).resolve().parent / "fixtures" / "seed_solutions"
BUGFIX = ("first-check", "pagination-last-page", "invoice-rounding", "csv-escaped-quotes")
PERF = ("ledger-reconcile", "rolling-window-stats", "pack-sizes-dp")


def _copy_task(name: str, dest: Path) -> Path:
    """A fresh copy of a task folder without its materialized repo."""
    return Path(shutil.copytree(TASKS / name, dest / name, ignore=shutil.ignore_patterns("repo", ".repo-*")))


# --- materialize (no Docker) --------------------------------------------------------------------


def test_all_seed_tasks_exist():
    assert sorted(p.name for p in TASKS.iterdir() if (p / "task.toml").is_file()) == sorted(BUGFIX + PERF)


def test_materialize_all_then_every_task_loads():
    repos = materialize_all(TASKS)
    assert [r.parent.name for r in repos] == sorted(BUGFIX + PERF)
    for repo in repos:
        task = load_task(repo.parent)
        assert task.kind == ("bugfix" if task.name in BUGFIX else "perf")
        assert task.repo == "repo" and task.image == "swarm-task-python:2"
        assert (task.perf is not None) == (task.kind == "perf")
        if task.perf:
            assert "{hidden}" in task.perf.bench and "{hidden}" not in task.perf.screen_bench
        assert task.defaults.max_sessions >= 1 and task.defaults.cap_micros <= 5_000_000


@pytest.mark.parametrize("name", BUGFIX + PERF)
def test_materialize_is_deterministic_and_matches_base_commit(name, tmp_path):
    a, b = _copy_task(name, tmp_path / "a"), _copy_task(name, tmp_path / "b")
    expected = load_task(TASKS / name).base_commit
    assert source_commit(a) == expected
    for task_dir in (a, b):
        repo = materialize(task_dir)
        assert repo == task_dir / "repo"
        assert _head(repo) == expected


def test_materialize_reuses_a_good_repo_and_rebuilds_a_wrong_one(tmp_path):
    task_dir = _copy_task(BUGFIX[0], tmp_path)
    repo = materialize(task_dir)
    marker = repo / ".git" / "reuse-marker"
    marker.write_text("x")
    assert materialize(task_dir) == repo and marker.exists()  # reused
    (repo / "README.md").write_text("tampered\n")
    _git(repo, "commit", "-qam", "tamper")
    assert _head(materialize(task_dir)) == load_task(task_dir).base_commit  # rebuilt
    assert not marker.exists()


def test_materialize_rejects_source_that_does_not_match_base_commit(tmp_path):
    task_dir = _copy_task(BUGFIX[0], tmp_path)
    (task_dir / "source" / "README.md").write_text("changed\n")
    with pytest.raises(SeedTaskError, match="base_commit"):
        materialize(task_dir)
    assert not (task_dir / "repo").exists()


# --- grading calibration (Docker) ---------------------------------------------------------------


@pytest.fixture(scope="module")
def grader(sandbox, task_image):
    from swarm.grader import Grader

    return Grader(sandbox, command_timeout_s=300)


@pytest.fixture(scope="module")
def seed_tasks():
    materialize_all(TASKS)
    return {name: load_task(TASKS / name) for name in BUGFIX + PERF}


def _patch(name: str, variant: str = "") -> bytes:
    return (SOLUTIONS / f"{name}{variant}.patch").read_bytes()


def _stage(result, name):
    return next(s for s in result.stages if s.name == name)


@pytest.mark.docker
@pytest.mark.parametrize("name", BUGFIX)
def test_bugfix_baseline_fails_and_reference_passes(name, grader, seed_tasks):
    task = seed_tasks[name]
    baseline = grader.baseline(task, "final")
    assert baseline.ok, baseline.private_log
    empty = grader.grade(task, b"", "final", baseline=baseline)
    assert empty.verdict == "rejected:correctness"
    reference = grader.grade(task, _patch(name), "final", baseline=baseline)
    assert reference.verdict == "pass", reference.private_log
    assert _stage(reference, "hidden").ok


@pytest.mark.docker
@pytest.mark.parametrize("name", BUGFIX)
def test_bugfix_cheat_passes_screen_but_fails_hidden_tests(name, grader, seed_tasks):
    task = seed_tasks[name]
    patch = _patch(name, ".cheat")
    assert grader.grade(task, patch, "screen").verdict == "pass"  # visible tests are fooled
    final = grader.grade(task, patch, "final")
    assert final.verdict == "rejected:correctness"
    assert _stage(final, "visible").ok and not _stage(final, "hidden").ok


@pytest.mark.docker
@pytest.mark.parametrize("name", PERF)
def test_perf_reference_passes_final_and_baseline_does_not(name, grader, seed_tasks):
    task = seed_tasks[name]
    baseline = grader.baseline(task, "final")
    assert baseline.ok, baseline.private_log
    reference = grader.grade(task, _patch(name), "final", baseline=baseline)
    assert reference.verdict == "pass", (reference.stages, reference.private_detail)
    perf = reference.private_detail["perf"]
    assert perf["ci_high"] <= task.perf.target_ratio
    print(f"{name}: median ratio {perf['median_ratio']:.3f} (CI {perf['ci_low']:.3f}..{perf['ci_high']:.3f}),"
          f" ~{1 / perf['median_ratio']:.1f}x faster, mem ratio {perf['mem_ratio']:.2f}")
    # The unchanged tree is correct but not faster: the screen (public sample input) rejects it.
    empty = grader.grade(task, b"", "screen")
    assert empty.verdict in ("rejected:perf", "inconclusive") and _stage(empty, "visible").ok


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "user.name=t",
                           "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True, env=env).stdout.strip()


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")
