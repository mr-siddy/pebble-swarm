"""Sandbox driver: one interface, a Docker implementation now (EC2/Firecracker later).

Hardening (spec §8.1): tini as pid 1 (`init=True`), read-only root filesystem, size-limited
tmpfs for /tmp, /work and /home/runner, a small /dev/shm, no SysV/POSIX IPC objects,
network off, all capabilities dropped except the few
the root-side tooling needs, no-new-privileges, CPU/memory/pid limits, swap capped at the
memory limit, nofile/fsize ulimits, and a client-side timeout on every Docker API call.

The container's main process runs as root, but **no untrusted command does**: `exec` runs the
root runner (`runner_script.py`, `python3 -I`), which drops to the given uid, caps output in the
container, enforces the timeout, and kills every process of that uid when the command ends.
Files go in by streaming a tar to `tar -x` as root (Docker's put_archive refuses read-only
root filesystems, even into tmpfs).
"""
from __future__ import annotations

import io
import json
import socket
import tarfile
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import docker
import requests
from docker.errors import NotFound
from docker.types import Ulimit

RUNNER_UID = 1000     # candidate code
BASELINE_UID = 1001   # baseline tree in the perf stage
OUTPUT_CAP = 256 * 1024            # bytes kept per stream, per command (cut inside the container)
API_TIMEOUT_S = 900                # Docker client socket timeout; > any command timeout
FSIZE_LIMIT = 256 * 1024 * 1024    # largest single file a sandboxed process may write
NOFILE_LIMIT = 1024
# Root-side tooling needs: setuid/setgid to drop privileges, kill to reap the untrusted uid,
# chown/fowner/dac_override to own trees, read reports and remove scratch dirs. Processes of
# non-root uids get no capabilities, and no-new-privileges blocks regaining them.
ROOT_CAPS = ["SETUID", "SETGID", "KILL", "CHOWN", "FOWNER", "DAC_OVERRIDE"]
# IPC objects outlive the processes that made them (and are shared across uids), so a bench
# could cache results between runs. The container's IPC namespace allows none at all; POSIX
# shared memory is plain files in /dev/shm, which the runner purges and SHM_SIZE keeps small.
NO_IPC_SYSCTLS = {"kernel.shmmax": "0", "kernel.shmall": "0", "kernel.shmmni": "0",
                  "kernel.msgmni": "0", "kernel.sem": "0 0 0 0", "fs.mqueue.queues_max": "0"}
SHM_SIZE = "16m"
CPU_SHARES, OOM_SCORE = 512, 500   # Docker's own values are 1024 and 0
EXEC_EXIT_WAIT_S = 30  # how long to wait for Docker to report a finished exec's exit code
_RUNNER = "\n\n".join((Path(__file__).with_name(n)).read_text() for n in ("junit.py", "runner_script.py"))


class SandboxError(RuntimeError):
    """A trusted (root-side) sandbox operation failed: the grade is an error, not a verdict."""


@dataclass(frozen=True)
class Mount:
    source: Path
    target: str
    read_only: bool = True


@dataclass(frozen=True)
class SandboxSpec:
    image: str
    name: str
    network: str = "none"
    mounts: tuple[Mount, ...] = ()
    cpus: float = 2.0
    memory: str | int = "2g"
    pids_limit: int = 512
    tmp_size: str = "512m"
    work_size: str | int = "1g"
    home_size: str = "64m"          # /home/runner tmpfs
    background: bool = False        # lets everything else have the processors first
    largest_file: int = FSIZE_LIMIT
    home_exec: bool = False         # agent CLIs (codex) run helper binaries from their HOME
    env: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecResult:
    exit_code: int            # raw: negative means killed by that signal
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    oom_killed: bool = False
    leftover: int = 0         # processes of the uid still alive when the command exited
    max_rss_kb: int = 0
    stdout_sha256: str = ""
    junit: dict | None = None  # report summary, when requested; None = no report written
    unkillable: bool = False   # processes of the uid could not all be stopped afterwards

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not (self.timed_out or self.oom_killed or self.unkillable)


def _add(tar: tarfile.TarFile, info: tarfile.TarInfo, data: bytes | None, uid: int) -> None:
    info.uid = info.gid = uid
    info.uname = info.gname = ""
    info.mtime = 0
    tar.addfile(info, io.BytesIO(data) if data is not None else None)


def _dir_entries(names: list[str]) -> list[str]:
    dirs = {"/".join(n.split("/")[:i]) for n in names for i in range(1, n.count("/") + 1)}
    return sorted(dirs)


def tar_bytes(files: dict[str, bytes], uid: int = RUNNER_UID, executable: frozenset[str] = frozenset()) -> bytes:
    """A deterministic tar of {relative path: content}, every entry (and parent dir) owned by `uid`."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for d in _dir_entries(list(files)):
            info = tarfile.TarInfo(d)
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            _add(tar, info, None, uid)
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755 if name in executable else 0o644
            _add(tar, info, data, uid)
    return buf.getvalue()


def retagged(archive: bytes, uid: int, replace: dict[str, bytes] | None = None) -> Iterator[bytes | memoryview]:
    """A tar (e.g. a tree archive) in pieces, with every entry owned by `uid`; the files in `replace` take the
    place of those of the same name. The contents are not copied: an archive can be as large as a project."""
    replace, whole = replace or {}, memoryview(archive)

    def header(info: tarfile.TarInfo) -> bytes:
        info.uid = info.gid = uid
        info.uname = info.gname = ""
        info.mtime = 0
        return info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape")

    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for m in tar:
            if m.name in replace:
                continue
            start, size = m.offset_data, m.size if m.isfile() else 0
            m.pax_headers = {}
            yield header(m)
            if size:
                yield whole[start:start + size]
                yield bytes(-size % tarfile.BLOCKSIZE)
    for name, data in replace.items():
        info = tarfile.TarInfo(name)
        info.size, info.mode = len(data), 0o644
        yield header(info) + data + bytes(-len(data) % tarfile.BLOCKSIZE)
    yield bytes(2 * tarfile.BLOCKSIZE)


def dir_files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _blocks(pieces: Iterable[bytes | memoryview], size: int = 256 * 1024) -> Iterator[bytes | memoryview]:
    """Small pieces joined, so that a thousand small files are not three thousand writes."""
    small = bytearray()
    for piece in pieces:
        if len(small) + len(piece) <= size:
            small += piece
            continue
        if small:
            yield bytes(small)
            small.clear()
        if len(piece) >= size:
            yield piece
        else:
            small += piece
    if small:
        yield bytes(small)


def _exec_result(out: dict) -> ExecResult:
    return ExecResult(
        exit_code=out["exit_code"], stdout=out["stdout"], stderr=out["stderr"],
        duration_s=out["seconds"], timed_out=out["timed_out"], oom_killed=out["oom_killed"],
        leftover=out["leftover"], max_rss_kb=out["max_rss_kb"],
        stdout_sha256=out["stdout_sha256"], junit=out["junit"], unkillable=out["unkillable"],
    )


class DockerSandbox:
    """`labels` are added to every container this sandbox creates (swarmd passes its instance
    label, swarm.instance=<id>, so its sweeps never touch another swarmd's containers). With `cgroup_parent`
    they are all in this control group, whose limits hold for all of them together."""

    def __init__(self, client: docker.DockerClient | None = None, api_timeout_s: int = API_TIMEOUT_S,
                 labels: dict[str, str] | None = None, cgroup_parent: str | None = None) -> None:
        self.client = client or docker.from_env(timeout=api_timeout_s)
        self.cgroup_parent = cgroup_parent
        self.labels = dict(labels or {})

    def image_id(self, image: str) -> str:
        return self.client.images.get(image).id

    def create(self, spec: SandboxSpec) -> str:
        container = self.client.containers.run(
            spec.image, command=["sleep", "infinity"], name=spec.name, detach=True,
            user="0", init=True, read_only=True, network_mode=spec.network,
            cap_drop=["ALL"], cap_add=ROOT_CAPS, security_opt=["no-new-privileges"],
            nano_cpus=int(spec.cpus * 1e9), mem_limit=spec.memory, memswap_limit=spec.memory,
            # if the machine runs out of memory, these end before the database, the gateway and other people's containers
            cpu_shares=CPU_SHARES if spec.background else None, oom_score_adj=OOM_SCORE,
            cgroup_parent=self.cgroup_parent, pids_limit=spec.pids_limit, sysctls=NO_IPC_SYSCTLS, shm_size=SHM_SIZE,
            ulimits=[Ulimit(name="nofile", soft=NOFILE_LIMIT, hard=NOFILE_LIMIT),
                     Ulimit(name="fsize", soft=spec.largest_file, hard=spec.largest_file)],
            tmpfs={"/tmp": f"size={spec.tmp_size},mode=1777,exec",
                   "/work": f"size={spec.work_size},mode=755,exec",
                   "/home/runner": f"size={spec.home_size},mode=700" + (",exec" if spec.home_exec else "")},
            environment=spec.env, labels={"swarm": "1", **self.labels, **spec.labels},
            volumes={str(m.source): {"bind": m.target, "mode": "ro" if m.read_only else "rw"}
                     for m in spec.mounts},
        )
        try:
            self.root(container.name, ["chown", f"{RUNNER_UID}:{RUNNER_UID}", "/home/runner"])
        except Exception:
            self.destroy(container.name)
            raise
        return container.name

    def memory(self, handle: str) -> dict[str, int]:
        """What the container uses now, in bytes by kind (`anon`, `shmem`, ...). Runs nothing in it."""
        now = self.client.api.stats(handle, stream=False, one_shot=True)
        return now.get("memory_stats", {}).get("stats") or {}

    def root(self, handle: str, argv: list[str], stdin: bytes | Iterable[bytes | memoryview] | None = None,
             out: BinaryIO | None = None) -> bytes:
        """Run a trusted command as root; raise SandboxError unless it exits 0. Returns stdout, unless it is
        written to `out` or there is `stdin`."""
        api = self.client.api
        ex = api.exec_create(handle, argv, user="0", stdin=stdin is not None)["Id"]
        if stdin is None:
            # piece by piece: docker's own way of collecting them copies everything again for each one
            kept, errors = [], []
            for piece, error in api.exec_start(ex, stream=True, demux=True):
                if piece:
                    (out.write if out is not None else kept.append)(piece)
                if error:
                    errors.append(error)
            got, err = b"".join(kept), b"".join(errors)
        else:
            sock = api.exec_start(ex, socket=True)
            raw = getattr(sock, "_sock", sock)
            for piece in _blocks([stdin] if isinstance(stdin, bytes) else stdin):
                raw.sendall(piece)
            raw.shutdown(socket.SHUT_WR)
            while raw.recv(65536):
                pass
            raw.close()
            got, err = b"", b""
        code = self._exit_code(ex)
        if code != 0:
            raise SandboxError(f"{argv[0]} exited {code}: {err.decode('utf-8', 'replace')[-500:]}")
        return got

    def _exit_code(self, exec_id: str) -> int | None:
        """The exec's exit code; Docker may report the stream closed before the exit is recorded."""
        deadline = time.monotonic() + EXEC_EXIT_WAIT_S
        while True:
            info = self.client.api.exec_inspect(exec_id)
            if not info["Running"] and info["ExitCode"] is not None:
                return info["ExitCode"]
            if time.monotonic() > deadline:
                return None
            time.sleep(0.05)

    def put_tree(self, handle: str, dest: str, archive: bytes, uid: int, replace: dict[str, bytes] | None = None) -> None:
        """Extract `archive` into a new directory `dest`, everything owned by `uid`, with the files in `replace`
        instead of its own. With uid 0 the tree is read-only to every sandboxed process (files 0644/0755, dirs 0755)."""
        self.root(handle, ["mkdir", "-m", "755", dest])
        self.root(handle, ["chown", f"{uid}:{uid}", dest])
        self.root(handle, ["tar", "-x", "--numeric-owner", "--no-overwrite-dir", "-C", dest, "-f", "-"],
                  stdin=retagged(archive, uid, replace))

    def put_files(self, handle: str, dest: str, files: dict[str, bytes], uid: int = RUNNER_UID) -> None:
        self.put_tree(handle, dest, tar_bytes(files, uid), uid)

    def read_file(self, handle: str, path: str) -> bytes:
        return self.root(handle, ["cat", path])

    def exec(self, handle: str, cmd: str, timeout_s: int, workdir: str = "/work",
             uid: int = RUNNER_UID, env: dict[str, str] | None = None, junit: bool = False,
             output_cap: int = OUTPUT_CAP) -> ExecResult:
        """Run untrusted `cmd` (via `sh -c`) as `uid`; see runner_script.py."""
        spec = {"op": "run", "cmd": cmd, "uid": uid, "cwd": workdir, "timeout": timeout_s,
                "cap": output_cap, "env": env or {}, "junit": junit}
        start = time.monotonic()
        try:
            out = self._runner(handle, spec)
        except requests.exceptions.RequestException:
            # The runner enforces the timeout itself; this is the backstop for a wedged exec.
            self.kill_uid(handle, uid)
            return ExecResult(-9, "", "docker exec timed out", time.monotonic() - start, timed_out=True)
        return _exec_result(out)

    def spawn(self, handle: str, cmd: str, timeout_s: int, result_path: str, workdir: str = "/work",
              uid: int = RUNNER_UID, env: dict[str, str] | None = None,
              output_cap: int = OUTPUT_CAP) -> str:
        """Start untrusted `cmd` like `exec`, but detached (for long-running agents): returns the
        Docker exec id. The runner's JSON result is written to `result_path` (choose a root-only
        location); poll `finished` and read it with `spawn_result`."""
        spec = {"op": "run", "cmd": cmd, "uid": uid, "cwd": workdir, "timeout": timeout_s,
                "cap": output_cap, "env": env or {}, "junit": False}
        # result files root-only (0600); the command itself keeps the default umask
        shell = '(umask 077 && : >"$3" && : >"$3.err") && exec python3 -I -c "$1" "$2" >"$3" 2>"$3.err"'
        api = self.client.api
        ex = api.exec_create(handle, ["sh", "-c", shell, "sh", _RUNNER, json.dumps(spec), result_path],
                             user="0")["Id"]
        api.exec_start(ex, detach=True)
        return ex

    def finished(self, exec_id: str) -> bool:
        info = self.client.api.exec_inspect(exec_id)
        return not info["Running"] and info["ExitCode"] is not None

    def spawn_result(self, handle: str, result_path: str) -> ExecResult | None:
        """The finished spawned command's result; None if the runner wrote none (it failed)."""
        try:
            return _exec_result(json.loads(self.read_file(handle, result_path)))
        except (SandboxError, ValueError, KeyError, TypeError):
            return None

    def kill_uid(self, handle: str, uid: int) -> int:
        """SIGKILL every process of `uid` until none is left. Returns how many were signalled."""
        out = self._runner(handle, {"op": "kill", "uid": uid})
        if not out["stopped"]:
            raise SandboxError(f"processes of uid {uid} survive SIGKILL")
        return out["killed"]

    def _runner(self, handle: str, spec: dict) -> dict:
        out = self.root(handle, ["python3", "-I", "-c", _RUNNER, json.dumps(spec)])
        return json.loads(out)

    def destroy(self, handle: str) -> None:
        try:
            self.client.containers.get(handle).remove(force=True)
        except NotFound:
            pass

    def sweep(self, labels: dict[str, str] | None = None) -> int:
        """Remove every container labelled `swarm=1` (and `labels`); for swarmd startup."""
        filters = ["swarm=1", *(f"{k}={v}" for k, v in (labels or {}).items())]
        found = self.client.containers.list(all=True, filters={"label": filters})
        for c in found:
            self.destroy(c.id)
        return len(found)
