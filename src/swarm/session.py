"""One agent session (spec §6 steps 3.3–3.4, §7.2): a fresh hardened container, the parent
artifact checked out, the CLI run headless, a lease watcher, and the patch collected.

Container: the grader's `DockerSandbox` hardening (read-only rootfs, caps dropped, tini, IPC
off, pid/memory/fsize limits, root-side runner) with the agent's needs: `spec.network`, processors,
memory and a `/work` as large as `swarm.capacity` says for this computer and project, and a 1 GiB
exec-allowed `HOME` (Node and codex's helper binaries). How much memory it really takes is noted in
`spec.usage` while it runs: the scheduler plans with it.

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

Collection never trusts anything the agent controls: the repo's `.git` is ignored. Root compares the
work tree with a list of the base commit's files that the agent cannot reach, and sends out only what is
different (`collect_script.py`; symlinks as links, never followed). The patch is computed on the host from
that and the task repo's base commit, in a scratch index and object directory (the task repo is not
modified). The patch is relative to the BASE commit (so
it contains the parent patch plus the agent's changes), is `git diff --binary` (binary, new,
deleted and mode changes included), and leaves out `HANDOFF.md`, which is returned separately.
Caches that python and pytest write by themselves (`__pycache__/`, `.pytest_cache/`) and installed packages
(`node_modules/`, `.venv/`) are left out unless the base commit tracks them: trying the project must not make
a good patch fail the gate.
Paths outside `allowed_paths` are collected too: the grader's gate rejects them later.
"""
from __future__ import annotations

import io
import logging
import os
import re
import shlex
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable
from uuid import UUID

from swarm import activity, capacity, db, leases, vitals
from swarm.agents import AGENT_IMAGE, CODEX_HOME, LOGIN_DIR, OUTPUT_PATHS, AgentRun, CliResult, parse_cli_output
from swarm.gate import _git, build_candidate, entries, write_blob
from swarm.grader import repo_path
from swarm.sandbox import RUNNER_UID, DockerSandbox, Mount, SandboxError, SandboxSpec
from swarm.tasks import CACHE_DIRS, Task

log = logging.getLogger("swarm.session")

HANDOFF = "HANDOFF.md"
WORK = "/work"
REPO = f"{WORK}/repo"
HOME = "/home/runner"
STATE = "/tmp/swarm-session"          # root-only (0700) under the sticky /tmp
MARKER = f"{STATE}/marker"
RESULT = f"{STATE}/runner.json"
POLL_S = 15.0
LOOK_S = 1.0                          # how often the agent's output is read for its steps
LOOK_BYTES = 1024 * 1024
STOP_WAIT_S = 30.0                    # how long the runner may take to report after a stop
RUNNER_GRACE_S = 60                   # the runner's own timeout backstop beyond session_timeout_s
SETUP_TIMEOUT_S = 120
MAX_HANDOFF_BYTES = 256 * 1024
BASE = f"{STATE}/base"
AGENT_SANDBOX = dict(pids_limit=1024, tmp_size="1g", home_size="1g", home_exec=True, background=True)
COLLECT = Path(__file__).with_name("collect_script.py").read_text()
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
    size: capacity.Size = capacity.container(None, 0)
    usage: capacity.Usage = field(default_factory=capacity.Usage)    # written while it runs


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
                                   labels={"swarm.attempt": str(spec.attempt_id)}, cpus=spec.size.cpus,
                                   memory=spec.size.memory, work_size=spec.size.work, **AGENT_SANDBOX))
        _prepare(sandbox, handle, base.archive, spec)
        del base            # as large as the project, and the session can take an hour
        if leases.renew(conn, spec.attempt_id, clock()):
            ended_by, exit_code = _run_and_watch(sandbox, handle, conn, spec, clock, poll_s, image)
        else:
            ended_by, exit_code = "lease_lost", -1
        with tempfile.TemporaryFile() as changed:
            sandbox.root(handle, ["python3", "-I", "-c", COLLECT, REPO, BASE], out=changed)
            changed.seek(0)
            patch, handoff = workspace_patch(repo, spec.task.base_commit, changed)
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
    sandbox.put_tree(handle, REPO, base_archive, RUNNER_UID, {HANDOFF: spec.handoff.encode()})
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
    # now, not at the end: the agent could have filled /tmp by then
    sandbox.root(handle, ["sh", "-c", 'cat > "$1"', "sh", BASE],
                 stdin=manifest(repo_path(spec.task), spec.task.base_commit))


def _run_and_watch(sandbox: DockerSandbox, handle: str, conn, spec: SessionSpec,
                   clock: Callable[[], datetime], poll_s: float, image: str) -> tuple[str, int]:
    cmd = shlex.join(spec.run.argv) + " >" + shlex.quote(spec.run.output_path)
    ex = sandbox.spawn(handle, cmd, spec.session_timeout_s + RUNNER_GRACE_S, RESULT, workdir=REPO,
                       env=spec.run.env)
    seen = _last_progress(conn, spec.attempt_id)
    t0 = last_progress = next_check = time.monotonic()
    next_check += poll_s
    ended_by = None
    steps, next_look = _Follower(sandbox, handle, conn, spec, clock, image), t0
    while not sandbox.finished(ex):
        now = time.monotonic()
        if now >= next_look:
            _note_memory(sandbox, handle, spec)
            steps.look()
            next_look = time.monotonic() + LOOK_S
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
    steps.finish()
    result = sandbox.spawn_result(handle, RESULT)
    if result is None or result.unkillable:
        return "error", -1 if result is None else result.exit_code
    if ended_by is None:
        ended_by = "timeout" if result.exit_code == 124 or result.timed_out else "completed"
    return ended_by, result.exit_code


def _note_memory(sandbox: DockerSandbox, handle: str, spec: SessionSpec) -> None:
    try:
        spec.usage.seen(sandbox.memory(handle))
    except Exception as e:  # noqa: BLE001 - only for planning the next sessions
        log.debug("session %s: its memory is not known: %r", spec.attempt_id, e)


class _Tail:
    """What is new in a file of the container."""

    def __init__(self, sandbox: DockerSandbox, handle: str, path: str) -> None:
        self.sandbox, self.handle, self.path, self.offset = sandbox, handle, path, 0

    def read(self) -> bytes:
        # `timeout`: under HOME the agent could put something in its place that never ends
        new = self.sandbox.root(self.handle, ["timeout", "10", "sh", "-c", '[ ! -f "$2" ] || tail -c "+$1" "$2" | head -c "$3"', "sh",
                                              str(self.offset + 1), self.path, str(LOOK_BYTES)])
        self.offset += len(new)
        return new


class _Follower:
    """Follows the agent's output and records its steps and how it is doing. That is only for showing, so trouble
    here ends the following, never the session."""

    def __init__(self, sandbox: DockerSandbox, handle: str, conn, spec: SessionSpec, clock, image: str) -> None:
        self.sandbox, self.handle, self.conn, self.spec, self.clock = sandbox, handle, conn, spec, clock
        self.agent, self.model = _agent_and_model(spec.run)
        self.limits = _Limits.of(image, self.model) if self.agent == "claude" else None
        self.vitals = vitals.Vitals(model=self.model, box=handle, cpus=spec.size.cpus, memory=spec.size.memory)
        ours = re.search(rb"^model_auto_compact_token_limit = (\d+)$", spec.run.files.get(f"{CODEX_HOME}/config.toml", b""), re.M)
        self.vitals.told_limit = int(ours[1]) if ours else 0
        listen = self.vitals.claude if self.agent == "claude" else self.vitals.codex
        self.reader, self.output = activity.Reader(self.agent, REPO, listen), _Tail(sandbox, handle, spec.run.output_path)
        self.record: _Tail | None = None            # Codex's own record of the session
        self.notes = activity.Reader(self.agent, REPO, listen)
        self.told: dict = {}
        self.broken = False

    def look(self) -> int:
        """Read what is new, at most LOOK_BYTES; how much that was."""
        if self.broken:
            return 0
        try:
            new = self.output.read()        # in root's /work: the agent can write to it but not put a link in its place
            if steps := self.reader.feed(new):
                activity.store(self.conn, self.spec.attempt_id, steps, self.clock())
            more = self._codex_record() if self.agent == "codex" else 0
            if self.limits and self.limits.ask(self.sandbox, self.handle) and not self.vitals.compact_at:
                self.vitals.limits(*self.limits.found)
            self.vitals.memory_used = self.spec.usage.now
            if (facts := self.vitals.facts()) != self.told:
                vitals.store(self.conn, self.spec.attempt_id, facts, self.clock())
                self.told = facts
            return max(len(new), more)
        except Exception as e:  # noqa: BLE001
            log.warning("session %s: its steps are no longer followed: %r", self.spec.attempt_id, e)
            self.broken = True
            return 0

    def _codex_record(self) -> int:
        """Codex prints its tokens only at the end, but writes them down after every answer."""
        if self.record is None:
            found = self.sandbox.root(self.handle, ["sh", "-c", 'find "$1/sessions" -type f -name "rollout-*.jsonl" 2>/dev/null | head -n 1',
                                                    "sh", CODEX_HOME]).decode("utf-8", "replace").strip()
            if not found:
                return 0
            self.record = _Tail(self.sandbox, self.handle, found)
        new = self.record.read()
        self.notes.feed(new)
        return len(new)

    def finish(self) -> None:
        for _ in range(32):      # the end of the output, up to a bound: the agent may have printed without end
            if self.look() < LOOK_BYTES:
                return


class _Limits:
    """When Claude Code compacts a conversation with a model. It says so itself (`/context`), without a request to
    anybody: asked once for each image and model, beside the first agent that uses them."""
    _known: dict[tuple[str, str], "_Limits"] = {}
    _lock = threading.Lock()

    def __init__(self, model: str) -> None:
        self.model, self.asked, self.found = model, False, None

    @classmethod
    def of(cls, image: str, model: str) -> "_Limits":
        with cls._lock:
            return cls._known.setdefault((image, model), cls(model))

    def ask(self, sandbox: DockerSandbox, handle: str) -> bool:
        with self._lock:
            first, self.asked = not self.asked, True
        if first:
            threading.Thread(target=self._ask, args=(sandbox, handle), daemon=True, name="swarm-limits").start()
        return self.found is not None

    def _ask(self, sandbox: DockerSandbox, handle: str) -> None:
        try:        # as a user of its own: neither root nor the agent, with none of the agent's files and no login
            said = sandbox.root(handle, ["sh", "-c", 'd=$(mktemp -d /tmp/ask.XXXXXX) && chown 65534:65534 "$d" && cd "$d" && '
                                         'setpriv --reuid=65534 --regid=65534 --clear-groups timeout -k 2 30 env -i PATH="$PATH" HOME="$d" TMPDIR="$d" '
                                         "DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 ANTHROPIC_AUTH_TOKEN=none "
                                         'ANTHROPIC_BASE_URL=http://127.0.0.1:9 claude -p --model "$1" /context; cd /; rm -rf "$d"', "sh", self.model])
            self.found = vitals.claude_limits(said.decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001 - the session may have ended meanwhile: the next one asks again
            log.debug("when Claude Code compacts %s is not known: %r", self.model, e)
            self.asked = False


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


def manifest(repo: Path, base: str) -> bytes:
    """The base commit's files, for `collect_script`. Without HANDOFF.md, so that it is always sent."""
    return b"".join(f"{mode} {sha}\t".encode() + os.fsencode(path) + b"\0"
                    for mode, sha, path, _ in entries(repo, base) if path != HANDOFF)


def _clean_name(name: str) -> str | None:
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or any(p.lower() == ".git" for p in parts):
        return None
    return "/".join(parts)


# made by tools, never by the agent: left out unless the base commit tracks them
LEFT_OUT = CACHE_DIRS | {"node_modules", ".venv"}


def _changes(changed: BinaryIO, tracked: set[bytes], objects: Path) -> tuple[bytes, str]:
    """(lines for `git update-index --index-info`, handoff) from what `collect_script` wrote. Contents go into
    `objects`. Files in LEFT_OUT directories count only if the base commit tracks them."""
    gone, new, handoff = [], [], ""
    with tarfile.open(fileobj=changed, mode="r|") as tar:
        for nth, m in enumerate(tar):
            if nth == 0:
                gone = [p for p in tar.extractfile(m).read().split(b"\0") if p]
                continue
            name = _clean_name(m.name)
            if name is None or not (m.isreg() or m.issym()):
                continue
            if name == HANDOFF:
                handoff = tar.extractfile(m).read(MAX_HANDOFF_BYTES).decode("utf-8", "replace") if m.isreg() else ""
                continue
            path = os.fsencode(name)
            if path not in tracked and LEFT_OUT.intersection(name.split("/")[:-1]):
                continue
            mode = "120000" if m.issym() else "100755" if m.mode & 0o111 else "100644"
            data = os.fsencode(m.linkname) if m.issym() else tar.extractfile(m).read()
            new.append(f"{mode} {write_blob(objects, data)}\t".encode() + path + b"\0")
    # removed ones first: a file may have taken the place of a folder, or a folder that of a file
    return b"".join([b"0 " + b"0" * 40 + b"\t" + p + b"\0" for p in gone] + new), handoff


def workspace_patch(repo: Path, base: str, changed: BinaryIO) -> tuple[bytes, str]:
    """(patch, handoff) for the changes `collect_script` found: `git diff --binary base` of the workspace,
    HANDOFF.md excluded from the patch and returned as text ("" if absent or not a file)."""
    fmt = _git(repo, "rev-parse", "--show-object-format").stdout.decode().strip()
    if fmt != "sha1":
        raise ValueError(f"unsupported object format {fmt!r}")
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode().strip()
    tracked = set(_git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", base).stdout.split(b"\0"))
    with tempfile.TemporaryDirectory(prefix="swarm-session-") as tmp:
        objdir = Path(tmp, "objects")
        objdir.mkdir()
        env = {"GIT_INDEX_FILE": f"{tmp}/index", "GIT_OBJECT_DIRECTORY": str(objdir),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        info, handoff = _changes(changed, tracked, objdir)
        _git(repo, "read-tree", base, env=env)
        if info:
            _git(repo, "update-index", "--add", "-z", "--index-info", env=env, stdin=info)
        patch = _git(repo, "diff", "--cached", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv",
                     base, "--", ".", f":(top,exclude){HANDOFF}", env=env).stdout
    return patch, handoff
