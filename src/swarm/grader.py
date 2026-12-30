"""Staged grading pipeline (spec §8).

gate (host, git) → baseline counts → build + visible tests → hidden tests (final only) → perf.

Every stage that runs code gets its own fresh container (see sandbox.py); candidate code always
runs as uid 1000, the baseline tree as uid 1001. Test runs are judged from a JUnit report the
root-side runner reads back, never from exit codes: a run passes iff the report exists, has no
failures or errors, and executed as many (non-skipped) tests as the same suite on the baseline
tree. Hidden data is copied only into the hidden-test and final-perf containers, and every
output of those containers goes only to `private_log`; `stages` carry counts and aggregates.

Test commands must be pytest: the runner adds `--junitxml=<random path>` via PYTEST_ADDOPTS.

Open tasks (typed by a person, no hidden tests) are judged by the project's own tests, which the
patch may add to:
  - every Python file it changed must compile;
  - it may not run fewer tests than the base tree does;
  - a failure the base tree does not have rejects it. Only failures the base tree already has
    make it `inconclusive`: nothing got worse, but the tests still do not pass;
  - if the base tree's tests cannot run here (say, a package is missing), a candidate whose tests
    cannot run either passes untested. `tested` in the visible stage says which it was, and the
    UI must say so too.
The final grade repeats this from scratch in new containers.
"""
from __future__ import annotations

import hashlib
import random
import secrets
import shlex
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from swarm import junit
from swarm.gate import build_candidate, tree_archive
from swarm.sandbox import BASELINE_UID, RUNNER_UID, DockerSandbox, ExecResult, SandboxSpec, dir_files, tar_bytes
from swarm.stats import decide
from swarm.tasks import HIDDEN_PLACEHOLDER, Task

GRADER_VERSION = "2"
COMMAND_TIMEOUT_S = 600
BASE, CAND = "/work/base", "/work/cand"
AGENTS_REPO = "/work/repo"             # session.REPO: commands of agents can have it in them
LOG_TAIL = 2000
MODES = ("screen", "final")
MAX_COMPILED = 500
VERDICTS = ("pass", "inconclusive", "rejected:apply", "rejected:gate", "rejected:build",
            "rejected:correctness", "rejected:perf", "baseline_failed")


@dataclass(frozen=True)
class Stage:
    name: str
    ok: bool
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GradeResult:
    mode: str
    verdict: str
    stages: tuple[Stage, ...]
    evaluator_version: str
    private_log: str = ""   # hidden-derived output; never published
    # Full stage records that may carry hidden-derived data (hidden test counts, final perf
    # statistics and per-pair timings): for the signed receipt, never for public stages.
    private_detail: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"


@dataclass(frozen=True)
class Baseline:
    """Executed-test counts of the baseline tree; cacheable per (task digest, mode)."""
    visible: int | None
    hidden: int | None      # None in screen mode
    reason: str | None = None
    private_log: str = ""
    failed_ids: tuple[str, ...] = ()   # open tasks: visible tests that already fail
    failed_total: int = 0              # may be more than the ids listed

    @property
    def ok(self) -> bool:
        return self.reason is None


def repo_path(task: Task) -> Path:
    repo = Path(task.repo)
    return repo if repo.is_absolute() else task.root / repo


def source_archive(task: Task) -> bytes:
    """The base commit's tree as a root-owned tar."""
    return tree_archive(repo_path(task), task.base_commit)


def evaluator_version(task: Task, image_id: str) -> str:
    return hashlib.sha256(f"{GRADER_VERSION}\n{task.digest}\n{image_id}".encode()).hexdigest()


def _exec_detail(r: ExecResult) -> dict[str, Any]:
    return {"exit_code": r.exit_code, "timed_out": r.timed_out, "oom_killed": r.oom_killed,
            "unkillable": r.unkillable, "seconds": round(r.duration_s, 3)}


def _public_output(r: ExecResult) -> dict[str, Any]:
    return {"stdout_tail": r.stdout[-LOG_TAIL:], "stderr_tail": r.stderr[-LOG_TAIL:]}


def _private(label: str, r: ExecResult) -> str:
    return (f"--- {label}: exit={r.exit_code} timed_out={r.timed_out} oom={r.oom_killed} "
            f"seconds={r.duration_s:.3f} junit={r.junit}\n{r.stdout}\n--- {label} stderr\n{r.stderr}\n")


def _run_reason(r: ExecResult) -> str | None:
    if r.unkillable:
        return "could not stop candidate processes"
    if r.timed_out:
        return "timed out"
    if r.oom_killed:
        return "killed: out of memory"
    return None


def _usable(r: ExecResult) -> bool:
    return r.junit is not None and "error" not in r.junit and not r.junit["collection_errors"]


def _open_baseline(r: ExecResult, log: str) -> Baseline:
    """Never a failure: visible is None when the project's tests cannot run here."""
    if not _usable(r):
        return Baseline(None, None, None, log)
    return Baseline(r.junit["executed"], None, None, log, tuple(r.junit["failed_ids"]), r.junit["failed_total"])


def _judge_open(r: ExecResult, base: Baseline) -> tuple[str | None, str | None, bool]:
    """(reason, verdict, whether any test ran) for an open task's test run."""
    if not _usable(r):
        if base.visible is None:
            return "the project's tests cannot run here", None, False
        reason = _run_reason(r) or ("a test file cannot be loaded" if r.junit and "error" not in r.junit
                                    else "no usable test report")
        return reason, "rejected:correctness", False
    s = r.junit
    if base.visible is not None and s["executed"] < base.visible:
        return (f"runs {s['executed']} tests, the original code runs {base.visible}", "rejected:correctness", True)
    if not s["failed_total"]:
        return None, None, s["executed"] > 0
    listed = not s["ids_truncated"] and base.failed_total == len(base.failed_ids)
    known = (set(s["failed_ids"]) <= set(base.failed_ids) if listed else s["failed_total"] <= base.failed_total)
    if known:
        return f"{s['failed_total']} failed, as in the original code", "inconclusive", True
    return f"{s['failures']} failed, {s['errors']} errors", "rejected:correctness", True


def _build_command(g: _Grade) -> str:
    """An open task's project may hold Python files that never compiled, so only the files the
    patch touched have to (the first MAX_COMPILED: the command line has a limit)."""
    if g.task.kind != "open":
        return g.task.checks.build
    changed = next(s.detail["changes"] for s in g.stages if s.name == "gate")
    files = [shlex.quote("./" + c["path"]) for c in changed if c["status"] != "D" and c["path"].endswith(".py")]
    return f"{g.task.checks.build} && python -m py_compile {' '.join(files[:MAX_COMPILED])}" if files else g.task.checks.build


@dataclass
class _Grade:
    task: Task
    mode: str
    seed: int
    version: str
    stages: list[Stage] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    private: dict[str, dict[str, Any]] = field(default_factory=dict)

    def done(self, verdict: str) -> GradeResult:
        return GradeResult(self.mode, verdict, tuple(self.stages), self.version, "".join(self.log),
                           self.private)


class Grader:
    def __init__(self, sandbox: DockerSandbox, command_timeout_s: int = COMMAND_TIMEOUT_S) -> None:
        self.sandbox = sandbox
        self.timeout = command_timeout_s

    # --- containers -----------------------------------------------------------------------------

    @contextmanager
    def _box(self, task: Task, role: str) -> Iterator[str]:
        handle = self.sandbox.create(SandboxSpec(
            image=task.image, name=f"swarm-grade-{role}-{secrets.token_hex(6)}",
            labels={"swarm.role": f"grade-{role}"}))
        try:
            yield handle
        finally:
            self.sandbox.destroy(handle)

    def _put_hidden(self, handle: str, task: Task) -> str:
        """Copy hidden/ in as root-owned, read-only files at a fresh random path."""
        path = f"/work/h{secrets.token_hex(8)}"
        self.sandbox.put_tree(handle, path, tar_bytes(dir_files(task.root / "hidden"), uid=0), uid=0)
        return path

    def _run(self, handle: str, cmd: str, uid: int, cwd: str, junit_report: bool = False) -> ExecResult:
        return self.sandbox.exec(handle, cmd, self.timeout, cwd, uid=uid, junit=junit_report)

    def _tests(self, handle: str, task: Task, cmd: str, expected: int) -> tuple[str | None, list[ExecResult]]:
        """Run a candidate suite, rerunning only when every failure is a declared flaky test."""
        runs: list[ExecResult] = []
        for _ in range(1 + task.checks.flaky_retries):
            r = self._run(handle, cmd, RUNNER_UID, CAND, junit_report=True)
            runs.append(r)
            reason = junit.failure_reason(r.junit, expected)
            if reason is None:
                return None, runs
            reason = _run_reason(r) or reason
            if not junit.rerunnable(r.junit, expected, task.checks.flaky):
                break
        return reason, runs

    # --- baseline -------------------------------------------------------------------------------

    def baseline(self, task: Task, mode: str) -> Baseline:
        """Executed-test counts of the visible (and, in final mode, hidden) suites on the base
        tree, run as uid 1001 in a container no candidate code ever touches."""
        log: list[str] = []
        with self._box(task, "baseline") as h:
            self.sandbox.put_tree(h, BASE, source_archive(task), uid=BASELINE_UID)
            r = self._run(h, task.checks.build, BASELINE_UID, BASE)
            log.append(_private("baseline build", r))
            if not r.ok:
                return Baseline(None, None, "baseline build failed", "".join(log))
            counts = {}
            suites = {"visible": task.checks.visible_tests}
            if mode == "final":
                suites["hidden"] = task.checks.hidden_tests.replace(HIDDEN_PLACEHOLDER, self._put_hidden(h, task))
            for name, cmd in suites.items():
                r = self._run(h, cmd, BASELINE_UID, BASE, junit_report=True)
                log.append(_private(f"baseline {name}", r))
                if task.kind == "open":
                    return _open_baseline(r, "".join(log))
                if r.junit is None or "error" in r.junit or r.junit["collection_errors"]:
                    return Baseline(None, None, f"baseline {name} tests produced no usable report", "".join(log))
                counts[name] = r.junit["executed"]
        return Baseline(counts["visible"], counts.get("hidden"), None, "".join(log))

    # --- grade ----------------------------------------------------------------------------------

    def grade(self, task: Task, patch: bytes, mode: str, seed: int | None = None,
              baseline: Baseline | None = None) -> GradeResult:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        g = _Grade(task, mode, secrets.randbits(32) if seed is None else seed,
                   evaluator_version(task, self.sandbox.image_id(task.image)))

        gate = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        g.stages.append(Stage("gate", gate.ok, {
            "changes": [{"status": c.status, "path": c.path, "mode": c.new_mode} for c in gate.changes],
            "reason": gate.reason}))
        if not gate.ok:
            return g.done(gate.verdict)

        base = baseline or self.baseline(task, mode)
        g.log.append(base.private_log)
        g.stages.append(Stage("baseline", base.ok, {"visible_tests": base.visible, "reason": base.reason}))
        if not base.ok:
            return g.done("baseline_failed")

        verdict = self._visible(g, gate.archive, base)
        if verdict is None and mode == "final" and task.kind != "open":
            verdict = self._hidden(g, gate.archive, base)
        if verdict is None and task.perf is not None:
            verdict = self._perf(g, gate.archive)
        return g.done(verdict or "pass")

    def _build(self, g: _Grade, handle: str, archive: bytes, public: bool) -> str | None:
        self.sandbox.put_tree(handle, CAND, archive, uid=RUNNER_UID)
        r = self._run(handle, _build_command(g), RUNNER_UID, CAND)
        if public:
            g.stages.append(Stage("build", r.ok, {"reason": _run_reason(r), **_exec_detail(r), **_public_output(r)}))
        else:
            g.log.append(_private("build", r))
        return None if r.ok else "rejected:build"

    def _visible(self, g: _Grade, archive: bytes, base: Baseline) -> str | None:
        with self._box(g.task, "visible") as h:
            if verdict := self._build(g, h, archive, public=True):
                return verdict
            if g.task.kind == "open":
                return self._open_tests(g, h, base)
            reason, runs = self._tests(h, g.task, g.task.checks.visible_tests, base.visible)
        last = runs[-1]
        g.stages.append(Stage("visible", reason is None, {
            "reason": reason, "runs": len(runs), "expected": base.visible, **(last.junit or {}),
            **_exec_detail(last), **_public_output(last)}))
        return None if reason is None else "rejected:correctness"

    def _open_tests(self, g: _Grade, handle: str, base: Baseline) -> str | None:
        r = self._run(handle, g.task.checks.visible_tests, RUNNER_UID, CAND, junit_report=True)
        reason, verdict, tested = _judge_open(r, base)
        g.stages.append(Stage("visible", verdict is None, {
            "reason": reason, "runs": 1, "expected": base.visible, "tested": tested,
            **(r.junit or {}), **_exec_detail(r), **_public_output(r)}))
        return verdict

    def _hidden(self, g: _Grade, archive: bytes, base: Baseline) -> str | None:
        with self._box(g.task, "hidden") as h:
            if verdict := self._build(g, h, archive, public=False):
                g.private["hidden"] = {"reason": "build failed"}
                g.stages.append(Stage("hidden", False, {"passed": False}))
                return verdict
            cmd = g.task.checks.hidden_tests.replace(HIDDEN_PLACEHOLDER, self._put_hidden(h, g.task))
            reason, runs = self._tests(h, g.task, cmd, base.hidden)
        for i, r in enumerate(runs):
            g.log.append(_private(f"hidden run {i + 1}", r))
        last = runs[-1].junit or {}
        # Public: pass/fail only. Counts go to private_detail; names and output to private_log.
        g.private["hidden"] = {
            "reason": reason, "runs": len(runs), "expected": base.hidden,
            **{k: last.get(k) for k in ("executed", "failures", "errors", "skipped")},
            **_exec_detail(runs[-1])}
        g.stages.append(Stage("hidden", reason is None, {"passed": reason is None}))
        return None if reason is None else "rejected:correctness"

    # --- an agent's own command -----------------------------------------------------------------

    def run_again(self, task: Task, patch: bytes, command: str, timeout_s: int) -> ExecResult:
        """Run what an agent says shows something (swarm.findings), on its result and where the agent had it. This judges nothing."""
        tree = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        if not tree.ok:
            raise ValueError(f"the patch cannot be used: {tree.reason}")
        with self._box(task, "note") as h:
            self.sandbox.put_tree(h, AGENTS_REPO, tree.archive, uid=RUNNER_UID)
            return self.sandbox.exec(h, command, timeout_s, AGENTS_REPO, uid=RUNNER_UID)

    # --- performance ----------------------------------------------------------------------------

    def _build_locked(self, handle: str, build: str, archive: bytes, dest: str, uid: int) -> ExecResult:
        self.sandbox.put_tree(handle, dest, archive, uid=uid)
        r = self._run(handle, build, uid, dest)
        self.sandbox.root(handle, ["chown", "-R", "0:0", dest])
        self.sandbox.root(handle, ["chmod", "-R", "go-w", dest])
        return r

    def _perf(self, g: _Grade, archive: bytes) -> str | None:
        perf, final = g.task.perf, g.mode == "final"
        if final:
            bench, pairs = perf.bench, perf.pairs
        else:
            bench = perf.screen_bench or (None if HIDDEN_PLACEHOLDER in perf.bench else perf.bench)
            pairs = perf.screen_pairs
        if bench is None:
            g.stages.append(Stage("perf", True, {"skipped": "bench needs hidden data"}))
            return None
        detail: dict[str, Any] = {"bench": g.mode, "pairs": pairs, "warmup_runs": perf.warmup_runs, "seed": g.seed}

        def finish(outcome: str, verdict: str | None) -> str | None:
            """Final-mode timings come from the hidden corpus: the public stage gets only the
            outcome category; the full record goes to private_detail. Screen data is public."""
            g.private["perf"] = detail
            public = {"bench": "final", "outcome": outcome} if final else {"outcome": outcome, **detail}
            g.stages.append(Stage("perf", verdict is None, public))
            return verdict

        def fail(verdict: str, outcome: str, reason: str, r: ExecResult | None = None) -> str:
            detail["reason"] = reason
            if r is not None:
                detail.update(_public_output(r))
            return finish(outcome, verdict)

        with self._box(g.task, "perf") as h:
            # Baseline first, before any candidate code runs. Each tree is locked read-only
            # (root-owned) after its build, so no run can alter the other tree or cache work
            # for a later run (the runner also purges shared scratch after every command).
            r = self._build_locked(h, g.task.checks.build, source_archive(g.task), BASE, BASELINE_UID)
            if not r.ok:
                return fail("baseline_failed", "baseline build failed", "baseline build failed", r)
            r = self._build_locked(h, g.task.checks.build, archive, CAND, RUNNER_UID)
            if not r.ok:
                return fail("rejected:build", "candidate build failed", "candidate build failed", r)
            if final:
                bench = bench.replace(HIDDEN_PLACEHOLDER, self._put_hidden(h, g.task))

            ref: list[str] = []

            def timed(who: str) -> tuple[ExecResult, str | None]:
                uid, cwd = (BASELINE_UID, BASE) if who == "baseline" else (RUNNER_UID, CAND)
                r = self._run(h, bench, uid, cwd)
                g.log.append(_private(f"perf {who}", r) if final else
                             f"perf {who}: {r.duration_s:.4f}s rss={r.max_rss_kb}KB exit={r.exit_code}\n")
                problem = _run_reason(r)
                if problem is None and r.exit_code != 0:
                    problem = f"exit code {r.exit_code}"
                if problem is None and r.leftover:
                    problem = f"{r.leftover} process(es) still running when the bench exited"
                if problem is None and ref and r.stdout_sha256 != ref[0]:
                    problem = "bench output differs from baseline"
                return r, problem

            # Reference baseline run: its stdout hash is what every later run must reproduce.
            r, problem = timed("baseline")
            if problem:
                return fail("baseline_failed", "baseline run invalid", f"baseline run invalid: {problem}", r)
            ref.append(r.stdout_sha256)
            rng = random.Random(g.seed)
            samples: dict[str, list[ExecResult]] = {"baseline": [], "candidate": []}
            for i in range(perf.warmup_runs + pairs):
                order = ["baseline", "candidate"]
                rng.shuffle(order)
                for who in order:
                    r, problem = timed(who)
                    if problem:
                        verdict = "baseline_failed" if who == "baseline" else "rejected:perf"
                        return fail(verdict, f"{who} run invalid", f"{who} run invalid: {problem}", r)
                    if i >= perf.warmup_runs:
                        samples[who].append(r)

        b, c = samples["baseline"], samples["candidate"]
        d = decide([r.duration_s for r in b], [r.duration_s for r in c], [r.max_rss_kb for r in b],
                   [r.max_rss_kb for r in c], perf.target_ratio, perf.mem_ratio_max, g.seed)
        detail.update(median_ratio=d.median_ratio, ci_low=d.ci_low, ci_high=d.ci_high,
                      mem_ratio=d.mem_ratio, reason=d.reason,
                      base_seconds=[r.duration_s for r in b], cand_seconds=[r.duration_s for r in c])
        if d.verdict == "pass":
            return finish("pass", None)
        if d.verdict == "inconclusive":
            return finish("inconclusive", "inconclusive")
        return finish("memory regression" if d.mem_ratio > perf.mem_ratio_max else "slower than target",
                      "rejected:perf")
