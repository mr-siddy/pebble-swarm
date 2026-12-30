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

With the project's environment (`env`, swarm.environment) an open task's project has its packages, and is also judged by what
else it has, each compared with the base tree (stages `checks` and `app`):
  - `npm run build` and `npm test`: one that worked on the base tree and fails now, twice, rejects the patch. If the patch
    changed what that command does, it proves nothing, and `changed_by_patch` says so;
  - the project is started: if it answered on the base tree and does not now, the patch is rejected.
A patch that changes package files is judged with packages of its own. If those cannot be installed because the files are
wrong, it is rejected. If only this computer cannot do it, a failure for want of a package does not count against it, any
other one does, and the result is at most `inconclusive`.

Hidden tests of what was asked (`prove`, swarm.proof) run after all of this, each time in a container of their own without a
network. The project runs as uid 1000, the tests as uid 1001, from a root-owned folder with a random name that only root and
uid 1001 can open. The process that decides loads nothing of the project: it starts isolated (-I) outside of the project, with
pytest and its plugins from the read-only image, no conftest, no settings and no variable of the project's environment. It asks
a helper that runs as uid 1000 to call the project's code, and gets back data; it reads the app over HTTP. Its report lies in a
folder that only uid 1001 can open. So a patch cannot read a test, stop it or write its report. What it can do:
  - see what a test asks of it (a request, a command, a function and its arguments) and answer to please it, without doing the
    work. A test only shows that what it tried came out right;
  - keep a test from running, by using up the memory or the time. Then it is failed or unproven, never proven;
  - attack Chromium with a page. The browser runs as uid 1001 and without a sandbox of its own, so a hole in it is a way to
    the tests and to the report, though not out of the container.
Why a test failed is for who wrote it (`Run.said`). Nothing else gets it.
"""
from __future__ import annotations

import hashlib
import io
import json
import posixpath
import random
import secrets
import shlex
import tarfile
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import urlsplit

from docker.errors import ImageNotFound

from swarm import environment, junit, proof
from swarm.environment import Check, Env, Start
from swarm.gate import build_candidate, tree_archive
from swarm.plans import Requirement
from swarm.sandbox import BASELINE_UID, RUNNER_UID, DockerSandbox, ExecResult, SandboxError, SandboxSpec, dir_files, tar_bytes
from swarm.stats import decide
from swarm.tasks import HIDDEN_PLACEHOLDER, Task

GRADER_VERSION = "2"
OPEN_VERSION = "4"         # of how open tasks are judged
COMMAND_TIMEOUT_S = 600
BASE, CAND = "/work/base", "/work/cand"
AGENTS_REPO = "/work/repo"             # session.REPO: commands of agents can have it in them
LOG_TAIL = 2000
APP_S = 60                 # how long a project may take until it answers
APP_RESULT = "/work/.app/result.json"
MODES = ("screen", "final")
MAX_COMPILED = 500
HANDS = "/work/.hands"     # who acts for the hidden tests in the project, as its user
PROVE_S, TEST_S = 600, 90  # for all hidden tests of a result; for those of one requirement
MAX_SHOT = 4 * 1024 * 1024
# and in a round of a swarm also "rejected:proof", and "rejected:parts": it is not the whole work (orchestrator.open_ends)
VERDICTS = ("pass", "inconclusive", "rejected:apply", "rejected:gate", "rejected:build",
            "rejected:correctness", "rejected:perf", "rejected:proof", "baseline_failed")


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
    # open tasks with an environment, as in the stages `checks` and `app`
    checks: tuple[dict[str, Any], ...] = ()
    app: dict[str, Any] | None = None
    generated: tuple[str, ...] = ()    # folders whose tracked files `npm run build` all wrote anew or removed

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
    version = OPEN_VERSION if task.kind == "open" else GRADER_VERSION
    return hashlib.sha256(f"{version}\n{task.digest}\n{image_id}".encode()).hexdigest()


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


def _only_lacks(r: ExecResult, base: Baseline, own: set[str]) -> bool:
    """Whether each test that fails, and did not before, could not import a package: not a module of the project."""
    s = r.junit
    if s is None or "error" in s or s["ids_truncated"] or not s["collection_errors"] and base.visible is not None and s["executed"] < base.visible:
        return False
    missing = s.get("missing_modules") or {}
    return all(i in missing and missing[i].split(".")[0] not in own for i in set(s["failed_ids"]) - set(base.failed_ids))


def _same(entry: dict[str, Any], check: Check) -> bool:
    return (entry["folder"], entry["name"]) == (check.folder, check.name)


def _worse(entry: dict[str, Any]) -> bool:
    return entry["before"] is True and not entry["ok"] and not entry["changed_by_patch"]


def _started(base: Baseline, command: str) -> bool | None:
    """None: it was not tried like this."""
    return base.app["started"] if base.app and base.app["command"] == command else None


def _generated(archive: bytes, before: bytes, after: bytes) -> tuple[str, ...]:
    """The largest folders of which the build wrote every tracked file anew, or removed it; not a folder that has nothing
    but another one, because that one says it better. `before`, `after`: what env_script's `seen` said."""
    def seen(raw: bytes) -> dict[bytes, bytes]:
        return {path: state for state, path in (rec.split(b"\t", 1) for rec in raw.split(b"\0") if rec)}
    was, now = seen(before), seen(after)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        names = [m.name for m in tar if not m.isdir()]
    touched: dict[str, bool] = {}
    for name in names:
        path, folders = name.encode("utf-8", "surrogateescape"), name.split("/")[:-1]
        for i in range(1, len(folders) + 1):
            at = "/".join(folders[:i])
            touched[at] = touched.get(at, True) and was.get(path) != now.get(path)
    whole = sorted(at for at, all_of_it in touched.items() if all_of_it)
    tops = [at for at in whole if not any(at.startswith(top + "/") for top in whole)]
    return tuple(posixpath.commonpath([posixpath.dirname(n) for n in names if n.startswith(top + "/")]) for top in tops)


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
    env: Env | None = None
    lacks: tuple[bool, frozenset[str]] = (False, frozenset())     # packages that could not be installed for the patch (Env.lacks)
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
    def _box(self, task: Task, role: str, env: Env | None = None) -> Iterator[str]:
        handle = self.sandbox.create(SandboxSpec(
            image=task.image, name=f"swarm-grade-{role}-{secrets.token_hex(6)}",
            labels={"swarm.role": f"grade-{role}"}, mounts=env.mounts() if env else ()))
        try:
            yield handle
        finally:
            self.sandbox.destroy(handle)

    def _put_hidden(self, handle: str, task: Task) -> str:
        """Copy hidden/ in as root-owned, read-only files at a fresh random path."""
        path = f"/work/h{secrets.token_hex(8)}"
        self.sandbox.put_tree(handle, path, tar_bytes(dir_files(task.root / "hidden"), uid=0), uid=0)
        return path

    def _put(self, handle: str, archive: bytes, dest: str, uid: int, env: Env | None) -> None:
        self.sandbox.put_tree(handle, dest, archive, uid=uid)
        if env:
            env.place(self.sandbox, handle, dest, uid)

    def _run(self, handle: str, cmd: str, uid: int, cwd: str, junit_report: bool = False, env: Env | None = None) -> ExecResult:
        return self.sandbox.exec(handle, cmd, self.timeout, cwd, uid=uid, junit=junit_report, env=env.variables(cwd) if env else None)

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

    def baseline(self, task: Task, mode: str, env: Env | None = None) -> Baseline:
        """Executed-test counts of the visible (and, in final mode, hidden) suites on the base
        tree, run as uid 1001 in a container no candidate code ever touches. With an environment also what else
        the project has."""
        env = env and env.there(self.sandbox)
        archive = source_archive(task)
        base = self._baseline(task, mode, archive, env)
        if env is None or not base.ok:
            return base
        checks, app, generated = self._project(task, archive, env, env.recipe.checks, find_generated=True)
        return replace(base, checks=tuple(checks), app=app, generated=generated)

    def _baseline(self, task: Task, mode: str, archive: bytes, env: Env | None) -> Baseline:
        log: list[str] = []
        with self._box(task, "baseline", env) as h:
            self._put(h, archive, BASE, BASELINE_UID, env)
            r = self._run(h, task.checks.build, BASELINE_UID, BASE, env=env)
            log.append(_private("baseline build", r))
            if not r.ok:
                return Baseline(None, None, "baseline build failed", "".join(log))
            counts = {}
            suites = {"visible": task.checks.visible_tests}
            if mode == "final":
                suites["hidden"] = task.checks.hidden_tests.replace(HIDDEN_PLACEHOLDER, self._put_hidden(h, task))
            for name, cmd in suites.items():
                r = self._run(h, cmd, BASELINE_UID, BASE, junit_report=True, env=env)
                log.append(_private(f"baseline {name}", r))
                if task.kind == "open":
                    return _open_baseline(r, "".join(log))
                if r.junit is None or "error" in r.junit or r.junit["collection_errors"]:
                    return Baseline(None, None, f"baseline {name} tests produced no usable report", "".join(log))
                counts[name] = r.junit["executed"]
        return Baseline(counts["visible"], counts.get("hidden"), None, "".join(log))

    # --- grade ----------------------------------------------------------------------------------

    def grade(self, task: Task, patch: bytes, mode: str, seed: int | None = None,
              baseline: Baseline | None = None, env: Env | None = None, base_env: Env | None = None) -> GradeResult:
        """`env`: of an open task's project with the patch; `base_env`: of the project without it."""
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        env, base_env = env and env.there(self.sandbox), base_env and base_env.there(self.sandbox)
        g = _Grade(task, mode, secrets.randbits(32) if seed is None else seed,
                   evaluator_version(task, self.sandbox.image_id(task.image)), env, env.lacks(base_env) if env else (False, frozenset()))

        gate = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        g.stages.append(Stage("gate", gate.ok, {
            "changes": [{"status": c.status, "path": c.path, "mode": c.new_mode} for c in gate.changes],
            "reason": gate.reason}))
        if not gate.ok:
            return g.done(gate.verdict)

        if env:
            g.stages.append(Stage("environment", env.ok, env.facts()))
            if env.fault and not (base_env and base_env.fault):
                return g.done("rejected:build")

        base = baseline or self.baseline(task, mode, **({"env": base_env} if base_env else {}))
        g.log.append(base.private_log)
        g.stages.append(Stage("baseline", base.ok, {"visible_tests": base.visible, "reason": base.reason}))
        if not base.ok:
            return g.done("baseline_failed")

        verdict = self._visible(g, gate.archive, base)
        if verdict is None and mode == "final" and task.kind != "open":
            verdict = self._hidden(g, gate.archive, base)
        if verdict is None and task.perf is not None:
            verdict = self._perf(g, gate.archive)
        if env and verdict != "rejected:build":
            if verdict in (None, "inconclusive"):
                verdict = self._other_checks(g, gate.archive, base) or verdict
            if verdict is None and any(g.lacks):
                verdict = "inconclusive"        # what was not seen to work here for want of them may still fail
        return g.done(verdict or "pass")

    def _build(self, g: _Grade, handle: str, archive: bytes, public: bool) -> str | None:
        self._put(handle, archive, CAND, RUNNER_UID, g.env)
        r = self._run(handle, _build_command(g), RUNNER_UID, CAND, env=g.env)
        if public:
            g.stages.append(Stage("build", r.ok, {"reason": _run_reason(r), **_exec_detail(r), **_public_output(r)}))
        else:
            g.log.append(_private("build", r))
        return None if r.ok else "rejected:build"

    def _visible(self, g: _Grade, archive: bytes, base: Baseline) -> str | None:
        with self._box(g.task, "visible", g.env) as h:
            if verdict := self._build(g, h, archive, public=True):
                return verdict
            if g.task.kind == "open":
                return self._open_tests(g, h, archive, base)
            reason, runs = self._tests(h, g.task, g.task.checks.visible_tests, base.visible)
        last = runs[-1]
        g.stages.append(Stage("visible", reason is None, {
            "reason": reason, "runs": len(runs), "expected": base.visible, **(last.junit or {}),
            **_exec_detail(last), **_public_output(last)}))
        return None if reason is None else "rejected:correctness"

    def _open_tests(self, g: _Grade, handle: str, archive: bytes, base: Baseline) -> str | None:
        r = self._run(handle, g.task.checks.visible_tests, RUNNER_UID, CAND, junit_report=True, env=g.env)
        reason, verdict, tested = _judge_open(r, base)
        lacking = {}                    # said wherever a failure is excused
        if verdict == "rejected:correctness" and g.lacks[0] and r.junit and r.junit.get("missing_modules"):
            if r.junit["collection_errors"]:        # the tests that can be loaded did not run
                r = self.sandbox.exec(handle, g.task.checks.visible_tests, self.timeout, CAND, uid=RUNNER_UID, junit=True,
                                      env=g.env.variables(CAND) | {"PYTEST_ADDOPTS": "--continue-on-collection-errors"})
            if _only_lacks(r, base, environment.own_modules(source_archive(g.task), archive)):
                reason, verdict, lacking = f"{reason}: packages are missing here", "inconclusive", {"lacking": True}
        g.stages.append(Stage("visible", verdict is None, {
            "reason": reason, "runs": 1, "expected": base.visible, "tested": tested,
            **lacking, **(r.junit or {}), **_exec_detail(r), **_public_output(r)}))
        return verdict

    # --- what else a project has ------------------------------------------------------------------

    def _other_checks(self, g: _Grade, archive: bytes, base: Baseline) -> str | None:
        """The project's own checks and its start, compared with the base tree."""
        checks, app, _ = self._project(g.task, archive, g.env, g.env.recipe.checks, before=base)
        was = {(b["folder"], b["name"]): b for b in base.checks}
        entries = []
        for entry in checks:
            b = was.get((entry["folder"], entry["name"]))
            entries.append({**entry, "before": b and b["ok"], "changed_by_patch": b is None or b["text"] != entry["text"]})
        entries += [{**b, "ok": False, "before": b["ok"], "changed_by_patch": True, "tail": "the patch took this command out"}
                    for b in base.checks if not any(_same(b, c) for c in g.env.recipe.checks)]
        python, folders = g.lacks
        own = environment.own_modules(source_archive(g.task), archive) if python else set()

        def excused(said: str, *at: str) -> bool:
            npm = bool(folders if "." in at else folders.intersection(at))          # one at the top can be about any folder
            return environment.for_lack(said, (python, npm), own)
        lost = [e for e in entries if _worse(e) and excused(e["tail"], e["folder"])]
        worse = [e for e in entries if _worse(e) and e not in lost]
        for e in lost:
            e["lacking"] = True
        if entries:
            g.stages.append(Stage("checks", not worse, {"list": [{k: v for k, v in e.items() if k != "text"} for e in entries]}))
        gone = False
        if app is not None:
            before = _started(base, app["command"])
            gone = before is True and not app["started"]
            if gone and excused(app["tail"], "."):
                gone, lost, app = False, [*lost, app], app | {"lacking": True}
            g.stages.append(Stage("app", not gone, {**app, "before": before}))
        if any(e["kind"] == "build" for e in worse):
            return "rejected:build"
        return "rejected:correctness" if worse or gone else "inconclusive" if lost else None

    def _project(self, task: Task, archive: bytes, env: Env, checks: Sequence[Check], *, before: Baseline | None = None,
                 find_generated: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any] | None, tuple[str, ...]]:
        """(the checks, the start, the generated folders) of a tree, in one container of its own. `before`: how it
        went on the base tree; what worked there gets a second try."""
        found: list[dict[str, Any]] = []
        app, generated = None, ()
        if not checks and env.recipe.start is None:
            return found, app, generated
        with self._box(task, "checks", env) as h:
            self._put(h, archive, CAND, RUNNER_UID, env)
            first = environment.script(self.sandbox, h, "seen", CAND) if find_generated else b""
            for check in checks:
                was = next((b for b in (before.checks if before else ()) if _same(b, check)), None)
                if was and was.get("timed_out"):
                    found.append({**was, "text": check.text})        # it does not end by itself: not worth the wait again
                    continue
                for _ in range(2 if was and was["ok"] else 1):
                    entry = self._check(h, check, env)
                    if entry["ok"]:
                        break
                found.append(entry)
            if find_generated and any(e["kind"] == "build" and e["ok"] for e in found):
                generated = _generated(archive, first, environment.script(self.sandbox, h, "seen", CAND))
            if env.recipe.start is not None:
                for _ in range(2 if before and _started(before, env.recipe.start.command) else 1):
                    app = self.start_app(h, env.recipe.start, env)
                    if app["started"]:
                        break
        return found, app, generated

    def _check(self, handle: str, check: Check, env: Env) -> dict[str, Any]:
        r = self.sandbox.exec(handle, check.name, self.timeout, f"{CAND}/{check.folder}", uid=RUNNER_UID,
                              env=env.variables(CAND) | ({"CI": "1"} if check.kind == "test" else {}))      # without CI some tests wait for changes
        said = (r.stdout + ("\n" if r.stdout and r.stderr else "") + r.stderr).strip()
        return {"name": check.name, "folder": check.folder, "kind": check.kind, "ok": r.ok, "timed_out": r.timed_out,
                "tail": said[-LOG_TAIL:] or _run_reason(r) or "", "text": check.text}

    def start_app(self, handle: str, start: Start, env: Env | None = None, *, keep: bool = False) -> dict[str, Any]:
        """Start the project that is at CAND as uid 1000 and wait until it answers: {"command", "url", "started", "tail"}.
        `keep`: leave it running if it did; `sandbox.kill_uid(handle, RUNNER_UID)` ends it."""
        parts = urlsplit(start.url) if start.port else None
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "") if parts else "/"
        self.sandbox.root(handle, ["mkdir", "-p", "-m", "700", APP_RESULT.rpartition("/")[0]])
        ex = self.sandbox.spawn(handle, start.command, self.timeout, APP_RESULT, CAND, uid=RUNNER_UID,
                                env=(env.variables(CAND) if env else {}) | {"PYTHONUNBUFFERED": "1", "NO_COLOR": "1"})
        until, answer = time.monotonic() + APP_S, {}
        while not answer and time.monotonic() < until and not self.sandbox.finished(ex):
            time.sleep(0.3)
            answer = json.loads(environment.script(self.sandbox, handle, "ask", str(start.port), path, str(RUNNER_UID)))
        port = answer.get("port")
        out = {"command": start.command, "url": start.url or (f"http://localhost:{port}" if port else ""), "started": bool(answer) and answer["status"] < 500}
        if keep and out["started"]:
            return out | {"tail": ""}
        self.sandbox.kill_uid(handle, RUNNER_UID)
        while not self.sandbox.finished(ex) and time.monotonic() < until + APP_S:
            time.sleep(0.1)
        r = self.sandbox.spawn_result(handle, APP_RESULT)
        said = (r.stdout + "\n" + r.stderr).strip()[-LOG_TAIL:] if r else ""
        return out | {"tail": f"it answered with status {answer['status']}\n{said}".strip() if answer and not out["started"] else said}

    def starts(self, task: Task, patch: bytes, start: Start, env: Env | None = None) -> dict[str, Any]:
        """Whether the project with `patch` can be started like this (as in the stage `app`). If so, keep it: environment.keep_start."""
        gate = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        if not gate.ok:
            raise ValueError(f"the patch does not apply: {gate.reason}")
        env = env and env.there(self.sandbox)
        with self._box(task, "app", env) as h:
            self._put(h, gate.archive, CAND, RUNNER_UID, env)
            for check in env.recipe.checks if env else ():
                if check.kind == "build":
                    self._check(h, check, env)          # some serve what the build made
            return self.start_app(h, start, env)

    def rebuild(self, task: Task, patch: bytes, folders: Sequence[str], env: Env) -> tuple[dict[str, bytes] | None, str]:
        """Build the project with `patch` and read what is then in `folders` (`Baseline.generated`): ({path: content}, "").
        (None, the end of what it printed) if the build fails. Those files take the place of all that `patch` has there."""
        gate = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        if not gate.ok:
            raise ValueError(f"the patch does not apply: {gate.reason}")
        env = env.there(self.sandbox)
        with self._box(task, "rebuild", env) as h:
            self._put(h, gate.archive, CAND, RUNNER_UID, env)
            for check in env.recipe.checks:
                if check.kind == "build" and not (entry := self._check(h, check, env))["ok"]:
                    return None, entry["tail"]
            with tempfile.TemporaryFile() as out:
                environment.script(self.sandbox, h, "read", CAND, *folders, out=out)
                out.seek(0)
                with tarfile.open(fileobj=out, mode="r|") as tar:
                    return {m.name: tar.extractfile(m).read() for m in tar if m.isreg()}, ""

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

    # --- hidden tests of what was asked ---------------------------------------------------------

    def prove(self, task: Task, patch: bytes, tests: bytes, wanted: Sequence[Requirement], env: Env | None = None, *, runs: int = 1,
              shot: bool = False) -> proof.ProofRun:
        """Run the hidden tests (an archive of proof.pack) of the requirements in `wanted` on the project with `patch`: each `runs` times,
        and one that does not pass three times, unless it then does. `env.recipe.start` is how the project is started. `shot`: also take
        a picture of its start page. Pages need environment.ensure_web_images: without them there is no browser."""
        gate = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        if not gate.ok:
            raise ValueError(f"the patch does not apply: {gate.reason}")
        env = env and env.there(self.sandbox)
        there = proof.unpack(tests) if tests else {}
        files = {r.id: there[r.id] for r in wanted if r.id in there}
        found: dict[int, list[proof.Run]] = {n: [] for n in files}
        started, picture, until = None, None, time.monotonic() + PROVE_S
        for nth in range(proof.RUNS):
            now = {n: t for n, t in files.items() if nth < runs or found[n][-1].kind != "passed"}
            if not now and not (shot and nth == 0):
                break
            app, one, taken = self._prove_once(task, gate.archive, now, env, shot and nth == 0, until)
            for n, run in one.items():
                found[n].append(run)
            started, picture = started or app, picture or taken
        return proof.ProofRun({n: tuple(x) for n, x in found.items()}, started, picture)

    def _prove_once(self, task: Task, archive: bytes, files: dict[int, bytes], env: Env | None, shot: bool,
                    until: float) -> tuple[bool | None, dict[int, proof.Run], bytes | None]:
        late = proof.Run("unable", said="All tests together took too long.")        # it did not get its own time: that says nothing
        if time.monotonic() >= until:
            return None, dict.fromkeys(files, late), None
        box = replace(task, image=self._web_image(task)) if shot or proof.uses_page(files) else task
        with self._box(box, "proof", env) as h:
            at, harness, me = f"/work/p{secrets.token_hex(8)}", proof.SCRIPT.encode(), str(BASELINE_UID)
            # before anything of the project is there to look
            self.sandbox.put_files(h, at, {"harness.py": harness, **{proof.name(n): t for n, t in files.items()}}, uid=0)
            self.sandbox.root(h, ["sh", "-c", 'chgrp -R "$2" "$1" && chmod 750 "$1" && mkdir -m 700 "$1/out" && chown "$2:$2" "$1/out"', "sh", at, me])
            self.sandbox.put_files(h, HANDS, {"hands.py": harness}, uid=0)
            self.sandbox.root(h, ["sh", "-c", 'mkdir "$1/at" && chown "$2:$2" "$1/at"', "sh", HANDS, str(RUNNER_UID)])
            self._put(h, archive, CAND, RUNNER_UID, env)
            started, url = None, None
            if env and env.recipe.start and (shot or proof.uses_app(files)):
                for check in env.recipe.checks:
                    if check.kind == "build":
                        self._check(h, check, env)              # some serve what the build made
                app = self.start_app(h, env.recipe.start, env, keep=True)
                started, url = app["started"], app["url"] if app["started"] else None
            if files:       # after the start, which ends everything of this user if it fails
                self.sandbox.spawn(h, f"exec python3 -I {HANDS}/hands.py hands {HANDS}/at/socket {CAND}", self.timeout + PROVE_S,
                                   f"{HANDS}/result.json", CAND, uid=RUNNER_UID, env=env.variables(CAND) if env else None)
            out = {}
            for n in files:
                left = until - time.monotonic()
                out[n] = self._judge(h, at, n, url, min(TEST_S, int(left) + 1)) if left > 0 else late
                if out[n].kind == "slow" and left < TEST_S:
                    out[n] = late
            return started, out, self._shot(h, at, url) if shot and url else None

    def _judge(self, handle: str, at: str, n: int, url: str | None, timeout_s: int) -> proof.Run:
        config, report = f"{at}/{n}.json", f"{at}/out/{n}.json"
        self.sandbox.root(handle, ["sh", "-c", 'umask 027 && cat > "$1" && chgrp "$2" "$1"', "sh", config, str(BASELINE_UID)], stdin=json.dumps({
            "tests": f"{at}/{proof.name(n)}", "report": report, "app": url, "hands": f"{HANDS}/at/socket", "browser": list(environment.CHROMIUM_ARGS)}).encode())
        r = self.sandbox.exec(handle, f"exec python3 -I {at}/harness.py judge {config}", timeout_s, "/", uid=BASELINE_UID)
        return proof.read_report(self._left(handle, report, 1 << 20), slow=r.timed_out)

    def _shot(self, handle: str, at: str, url: str) -> bytes | None:
        path = f"{at}/out/shot.png"
        self.sandbox.exec(handle, f"exec python3 -I {at}/harness.py shot {shlex.quote(url)} {path}", TEST_S, "/", uid=BASELINE_UID)
        picture = self._left(handle, path, MAX_SHOT + 1)
        return picture if picture and proof.is_picture(picture, MAX_SHOT) else None

    def _left(self, handle: str, path: str, most: int) -> bytes | None:
        """A plain file that uid 1001 made, or None."""
        try:
            return self.sandbox.root(handle, ["sh", "-c", 'test -f "$1" && ! test -L "$1" && head -c "$2" "$1"', "sh", path, str(most)])
        except SandboxError:
            return None

    def _web_image(self, task: Task) -> str:
        web, _ = environment.images(True, task.image, "")
        try:
            self.sandbox.image_id(web)
        except ImageNotFound:
            return task.image
        return web

    # --- an agent's own command -----------------------------------------------------------------

    def run_again(self, task: Task, patch: bytes, command: str, timeout_s: int, env: Env | None = None) -> ExecResult:
        """Run what an agent says shows something (swarm.findings), on its result and where the agent had it. This judges nothing."""
        tree = build_candidate(repo_path(task), task.base_commit, patch, task.allowed_paths, task.protected)
        if not tree.ok:
            raise ValueError(f"the patch cannot be used: {tree.reason}")
        with self._box(task, "note", env) as h:
            self._put(h, tree.archive, AGENTS_REPO, RUNNER_UID, env)
            return self.sandbox.exec(h, command, timeout_s, AGENTS_REPO, uid=RUNNER_UID, env=env.variables(AGENTS_REPO) if env else None)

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
