"""One agent session (spec §6 steps 3.3–3.4, §7.2): a fresh hardened container, the parent
artifact checked out, the CLI run headless, a lease watcher, and the patch collected.

Container: the grader's `DockerSandbox` hardening (read-only rootfs, caps dropped, tini, IPC
off, pid/memory/fsize limits, root-side runner) with the agent's needs: `spec.network`, 4 GiB of
memory, a 2 GiB `/work` and a 1 GiB exec-allowed `HOME` (Node and codex's helper binaries).

Workspace: `/work/repo` is the base tree with the parent patch applied (`gate.build_candidate`,
exactly what the grader would build) plus `HANDOFF.md`, committed once by uid 1000 so the agent
starts on a clean tree. `/work` itself stays root-owned: the agent owns only the repo and its
output file. Watcher state lives in a root-only directory under the sticky `/tmp`.

Agent: `run.argv` is started detached through the root-side runner (`DockerSandbox.spawn`) as
uid 1000 with cwd /work/repo, stdin closed and stdout redirected to `run.output_path`.

Watcher (every `poll_s`): progress is a newer `attempts.last_progress_at` (the gateway records
one per authorised request) or a workspace change since the last check. While the last progress
is within `idle_timeout_s` the lease is renewed; `renew` failing ends the session as
`lease_lost`, no progress for `idle_timeout_s` as `idle`, wall time over `session_timeout_s` as
`timeout`. Owner-subscription sessions never touch the gateway, so for them only workspace
changes count. When the CLI exits on its own the session is `completed` whatever its exit status
(`cli.ok` says whether the CLI succeeded), except exit 124, the `timeout` wrapper in `run.argv`,
which is a `timeout`. `error` means the runner could not report on, or stop, the agent.
Stopping kills every uid-1000 process; then the workspace is collected.

Collection never trusts anything the agent controls: the repo's `.git` is ignored. The work tree
is tarred by root (`tar` stores symlinks as links, never follows them) and the patch is computed
on the host from the tar's contents against the task repo's base commit, in a scratch index and
object directory (the task repo is not modified). The patch is relative to the BASE commit (so
it contains the parent patch plus the agent's changes), is `git diff --binary` (binary, new,
deleted and mode changes included), and leaves out `HANDOFF.md`, which is returned separately.
Caches that python and pytest write by themselves (`__pycache__/`, `.pytest_cache/`) are left out
unless the base commit tracks them: running the tests must not make a good patch fail the gate.
Paths outside `allowed_paths` are collected too: the grader's gate rejects them later.
"""
from __future__ import annotations

import hashlib
import io
import os
import shlex
import tarfile
import tempfile
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import UUID

from swarm import db, leases
from swarm.agents import AGENT_IMAGE, LOGIN_DIR, OUTPUT_PATHS, AgentRun, CliResult, parse_cli_output
from swarm.gate import _git, build_candidate
from swarm.grader import repo_path
from swarm.sandbox import RUNNER_UID, DockerSandbox, Mount, SandboxError, SandboxSpec, retag_tar
from swarm.tasks import CACHE_DIRS, Task

HANDOFF = "HANDOFF.md"
WORK = "/work"
REPO = f"{WORK}/repo"
HOME = "/home/runner"
STATE = "/tmp/swarm-session"          # root-only (0700) under the sticky /tmp
MARKER = f"{STATE}/marker"
RESULT = f"{STATE}/runner.json"
POLL_S = 15.0
STOP_WAIT_S = 30.0                    # how long the runner may take to report after a stop
RUNNER_GRACE_S = 60                   # the runner's own timeout backstop beyond session_timeout_s
SETUP_TIMEOUT_S = 120
MAX_HANDOFF_BYTES = 256 * 1024
AGENT_SANDBOX = dict(cpus=2.0, memory="4g", pids_limit=1024, tmp_size="1g", work_size="2g",
                     home_size="1g", home_exec=True)
GIT_IDENTITY = ("swarm", "swarm@localhost")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class SessionSpec:
    task: Task
    parent_patch: bytes             # b"" for the baseline parent
    handoff: str                    # HANDOFF.md content placed in the repo root
    run: AgentRun                   # from agents.build_run
    attempt_id: UUID
    network: str                    # INTERNAL_NETWORK in api mode; a normal bridge in owner_subscription
    session_timeout_s: int
    idle_timeout_s: int = 600
    login_volume: str | None = None   # a subscription's login volume, mounted at LOGIN_DIR


@dataclass(frozen=True)
class SessionResult:
    patch: bytes                    # `git diff --binary <base>` of the workspace, excluding HANDOFF.md
    handoff: str                    # updated HANDOFF.md ("" if deleted)
    cli: CliResult
    exit_code: int
    ended_by: str                   # completed | timeout | idle | lease_lost | error
    duration_s: float


def run_session(sandbox: DockerSandbox, db_url: str, spec: SessionSpec,
                clock: Callable[[], datetime] = utcnow, *, image: str = AGENT_IMAGE,
                name: str | None = None, poll_s: float = POLL_S) -> SessionResult:
    """Run one agent session end to end; the container is always destroyed.

    Raises (after cleanup) if the workspace cannot be set up or collected: ValueError for a bad
    spec (parent patch that does not build, files outside HOME), SandboxError for Docker-side
    failures."""
    _check(spec)
    repo = repo_path(spec.task)
    start = time.monotonic()
    base = build_candidate(repo, spec.task.base_commit, spec.parent_patch, ("**",), ())
    if not base.ok:
        raise ValueError(f"parent patch does not apply to the base commit: {base.reason}")
    handle = name or f"swarm-agent-{spec.attempt_id.hex[:12]}"
    conn = db.connect(db_url)
    try:
        sandbox.destroy(handle)   # a leftover from a crashed run of this attempt
        mounts = (Mount(Path(spec.login_volume), LOGIN_DIR, read_only=False),) if spec.login_volume else ()
        sandbox.create(SandboxSpec(image=image, name=handle, network=spec.network, mounts=mounts,
                                   labels={"swarm.attempt": str(spec.attempt_id)}, **AGENT_SANDBOX))
        _prepare(sandbox, handle, base.archive, spec)
        if leases.renew(conn, spec.attempt_id, clock()):
            ended_by, exit_code = _run_and_watch(sandbox, handle, conn, spec, clock, poll_s)
        else:
            ended_by, exit_code = "lease_lost", -1
        tree = sandbox.root(handle, ["tar", "-c", "--exclude=.git", "-C", REPO, "."])
        patch, handoff = workspace_patch(repo, spec.task.base_commit, tree)
        agent, model = _agent_and_model(spec.run)
        cli = parse_cli_output(agent, sandbox.read_file(handle, spec.run.output_path), model=model)
        return SessionResult(patch, handoff, cli, exit_code, ended_by, time.monotonic() - start)
    finally:
        try:
            sandbox.destroy(handle)
        finally:
            conn.close()


def _check(spec: SessionSpec) -> None:
    out = os.path.normpath(spec.run.output_path)
    if not out.startswith(WORK + "/") or out.startswith(REPO + "/") or out.count("/") != 2:
        raise ValueError(f"output_path must be a file directly in {WORK} (not in the repo): {out!r}")
    for path in (*spec.run.files, *spec.run.links):
        if not path.startswith(HOME + "/") or ".." in path.split("/") or os.path.normpath(path) != path:
            raise ValueError(f"run.files paths must be under {HOME}: {path!r}")
    if spec.session_timeout_s <= 0 or spec.idle_timeout_s <= 0:
        raise ValueError("session_timeout_s and idle_timeout_s must be positive")


def _prepare(sandbox: DockerSandbox, handle: str, base_archive: bytes, spec: SessionSpec) -> None:
    sandbox.put_tree(handle, REPO, _with_handoff(base_archive, spec.handoff.encode()), RUNNER_UID)
    name, email = GIT_IDENTITY
    init = sandbox.exec(handle, (
        "git init -q -b main && git config user.name " + shlex.quote(name)
        + " && git config user.email " + shlex.quote(email)
        + " && git add -A && git commit -q --no-verify -m base"), SETUP_TIMEOUT_S, workdir=REPO)
    if not init.ok:
        raise SandboxError(f"git init in the workspace failed: {init.stderr[-500:]}")
    # After the git step: the runner clears uid-1000 files from HOME when a command ends.
    if spec.run.files:
        sandbox.root(handle, ["tar", "-x", "--numeric-owner", "--no-overwrite-dir", "-C", HOME, "-f", "-"],
                     stdin=_home_tar(spec.run.files))
    for path, target in spec.run.links.items():   # beside a file above, so the directory exists
        sandbox.root(handle, ["ln", "-s", target, path])
        sandbox.root(handle, ["chown", "-h", f"{RUNNER_UID}:{RUNNER_UID}", path])
    sandbox.root(handle, ["install", "-o", str(RUNNER_UID), "-g", str(RUNNER_UID), "-m", "600",
                          "/dev/null", spec.run.output_path])
    sandbox.root(handle, ["mkdir", "-m", "700", STATE])
    sandbox.root(handle, ["touch", MARKER])


def _run_and_watch(sandbox: DockerSandbox, handle: str, conn, spec: SessionSpec,
                   clock: Callable[[], datetime], poll_s: float) -> tuple[str, int]:
    cmd = shlex.join(spec.run.argv) + " >" + shlex.quote(spec.run.output_path)
    ex = sandbox.spawn(handle, cmd, spec.session_timeout_s + RUNNER_GRACE_S, RESULT, workdir=REPO,
                       env=spec.run.env)
    seen = _last_progress(conn, spec.attempt_id)
    t0 = last_progress = next_check = time.monotonic()
    next_check += poll_s
    ended_by = None
    while not sandbox.finished(ex):
        now = time.monotonic()
        if now - t0 >= spec.session_timeout_s:
            ended_by = "timeout"
            break
        if now >= next_check:
            next_check = now + poll_s
            db_progress = _last_progress(conn, spec.attempt_id)
            if db_progress != seen or _workspace_changed(sandbox, handle):
                seen, last_progress = db_progress, now
            if now - last_progress >= spec.idle_timeout_s:
                ended_by = "idle"
                break
            if not leases.renew(conn, spec.attempt_id, clock()):
                ended_by = "lease_lost"
                break
        time.sleep(max(0.0, min(0.5, poll_s, next_check - time.monotonic())))
    if ended_by is not None:
        try:
            sandbox.kill_uid(handle, RUNNER_UID)
        except SandboxError:
            return "error", -1
    deadline = time.monotonic() + STOP_WAIT_S
    while not sandbox.finished(ex) and time.monotonic() < deadline:
        time.sleep(0.1)
    result = sandbox.spawn_result(handle, RESULT)
    if result is None or result.unkillable:
        return "error", -1 if result is None else result.exit_code
    if ended_by is None:
        ended_by = "timeout" if result.exit_code == 124 or result.timed_out else "completed"
    return ended_by, result.exit_code


def _last_progress(conn, attempt_id: UUID):
    row = conn.execute("SELECT last_progress_at FROM attempts WHERE id = %s", (attempt_id,)).fetchone()
    return row["last_progress_at"] if row else None


def _workspace_changed(sandbox: DockerSandbox, handle: str) -> bool:
    """Anything in the repo modified since the previous check? The new marker is set before
    the scan, so a change during the scan is seen now or next time, never missed."""
    script = ('touch "$1.new" && find "$2" -newer "$1" -print -quit; mv "$1.new" "$1"')
    return bool(sandbox.root(handle, ["sh", "-c", script, "sh", MARKER, REPO]).strip())


def _agent_and_model(run: AgentRun) -> tuple[str, str]:
    """Which CLI `run` describes (by its output file) and the model it was given."""
    agent = {path: a for a, path in OUTPUT_PATHS.items()}.get(run.output_path, "claude")
    args = run.argv[: run.argv.index("--")] if "--" in run.argv else run.argv
    for flag in ("--model", "-m"):
        if flag in args[:-1]:
            return agent, args[args.index(flag) + 1]
    return agent, ""


# --- tars ------------------------------------------------------------------------------------


def _with_handoff(archive: bytes, handoff: bytes) -> bytes:
    """The base tree archive with HANDOFF.md (replacing any in the tree) at the root."""
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tin, \
            tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tout:
        for m in tin.getmembers():
            if m.name != HANDOFF:
                tout.addfile(m, tin.extractfile(m) if m.isfile() else None)
        info = tarfile.TarInfo(HANDOFF)
        info.size, info.mode, info.mtime = len(handoff), 0o644, 0
        tout.addfile(info, io.BytesIO(handoff))
    return retag_tar(out.getvalue(), RUNNER_UID)


def _home_tar(files: dict[str, bytes]) -> bytes:
    """run.files as a tar relative to HOME: owned by uid 1000, files 0600, new dirs 0700."""
    rel = {p[len(HOME) + 1:]: data for p, data in files.items()}
    dirs = sorted({"/".join(n.split("/")[:i]) for n in rel for i in range(1, n.count("/") + 1)})
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data in [(d, None) for d in dirs] + sorted(rel.items()):
            info = tarfile.TarInfo(name)
            info.uid = info.gid = RUNNER_UID
            if data is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o700
            else:
                info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


# --- collection ------------------------------------------------------------------------------


def _clean_name(name: str) -> str | None:
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or any(p.lower() == ".git" for p in parts):
        return None
    return "/".join(parts)


def _workspace_entries(tree: bytes) -> dict[str, tuple[str, bytes]]:
    """{path: (git mode, content)} for regular files and symlinks in a workspace tar. Hard links
    resolve to their target's content; other file types (fifos, devices) are skipped."""
    entries: dict[str, tuple[str, bytes]] = {}
    with tarfile.open(fileobj=io.BytesIO(tree)) as tar:
        for m in tar:
            name = _clean_name(m.name)
            if name is None:
                continue
            if m.isreg():
                entries[name] = ("100755" if m.mode & 0o111 else "100644", tar.extractfile(m).read())
            elif m.issym():
                entries[name] = ("120000", os.fsencode(m.linkname))
            elif m.islnk():
                target = entries.get(_clean_name(m.linkname) or "")
                if target is not None:
                    entries[name] = target
    return entries


def _write_blob(objects: Path, data: bytes) -> str:
    raw = b"blob %d\0" % len(data) + data
    sha = hashlib.sha1(raw).hexdigest()
    path = objects / sha[:2] / sha[2:]
    if not path.exists():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(zlib.compress(raw))
    return sha


def _drop_new_caches(repo: Path, base: str, entries: dict[str, tuple[str, bytes]]) -> None:
    """Leave out files in tool cache directories, except those the base commit tracks."""
    caches = [p for p in entries if CACHE_DIRS.intersection(p.split("/")[:-1])]
    if caches:
        tracked = set(_git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", base).stdout.split(b"\0"))
        for p in caches:
            if os.fsencode(p) not in tracked:
                del entries[p]


def workspace_patch(repo: Path, base: str, tree: bytes) -> tuple[bytes, str]:
    """(patch, handoff) for a workspace tar: `git diff --binary base` of the tree's files,
    HANDOFF.md excluded from the patch and returned as text ("" if absent or not a file)."""
    entries = _workspace_entries(tree)
    handoff_entry = entries.pop(HANDOFF, None)
    _drop_new_caches(repo, base, entries)
    handoff = ""
    if handoff_entry is not None and handoff_entry[0] != "120000":
        handoff = handoff_entry[1][:MAX_HANDOFF_BYTES].decode("utf-8", "replace")
    fmt = _git(repo, "rev-parse", "--show-object-format").stdout.decode().strip()
    if fmt != "sha1":
        raise ValueError(f"unsupported object format {fmt!r}")
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode().strip()
    with tempfile.TemporaryDirectory(prefix="swarm-session-") as tmp:
        objdir = Path(tmp, "objects")
        objdir.mkdir()
        env = {"GIT_INDEX_FILE": f"{tmp}/index", "GIT_OBJECT_DIRECTORY": str(objdir),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        info = b"".join(f"{mode} {_write_blob(objdir, data)}\t".encode() + os.fsencode(path) + b"\0"
                        for path, (mode, data) in sorted(entries.items()))
        _git(repo, "read-tree", "--empty", env=env)
        if info:
            _git(repo, "update-index", "--add", "-z", "--index-info", env=env, stdin=info)
        patch = _git(repo, "diff", "--cached", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv",
                     base, "--", ".", f":(top,exclude){HANDOFF}", env=env).stdout
    return patch, handoff
