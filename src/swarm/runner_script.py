"""In-container runner for untrusted commands. Runs as root with `python3 -I` (no user site, no
environment hooks, no script-dir on sys.path); stdlib only.

The sandbox passes this file's source (after junit.py's) with `-c` and one JSON argument:
  {"op": "run", "cmd", "uid", "cwd", "timeout", "cap", "env", "junit"}  -> one JSON line
  {"op": "kill", "uid"}                                                  -> {"killed": n}

`run` starts `sh -c cmd` as `uid` in a new session with a fresh empty HOME and TMPDIR, keeps the
first `cap` bytes of stdout/stderr (hashing all of stdout), and enforces `timeout` by killing
every process of `uid`. When the command exits it records how many processes of `uid` are still
alive (orphaned background work), then kills them all and removes the uid's files from /tmp,
/dev/shm and /home/runner. Wall time and peak RSS (wait4 rusage of
the command and the descendants it waited for) are measured here, outside the candidate's
reach. With `junit`, pytest is pointed (via PYTEST_ADDOPTS) at a random report path inside a
fresh root-owned directory, and the report is parsed here.
"""
import hashlib
import json
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

try:
    summarize  # noqa: B018 - defined by junit.py, which the sandbox prepends
except NameError:
    from swarm.junit import summarize

MAX_REPORT = 16 * 1024 * 1024
PATH = "/usr/local/bin:/usr/bin:/bin"


def uid_pids(uid: int) -> list[int]:
    """Live (non-zombie) processes whose real uid is `uid`."""
    pids = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/status") as f:
                fields = dict(line.split(":", 1) for line in f if ":" in line)
        except OSError:
            continue
        if fields.get("Uid", "").split()[:1] == [str(uid)] and not fields.get("State", "").strip().startswith("Z"):
            pids.append(int(name))
    return pids


class Reaper:
    """A root child forked before the command starts, so it exists even once a fork bomb has
    used up the pids limit. Fired, it drops to `uid` and calls kill(-1, SIGKILL): the kernel
    signals every process of that uid in one pass over the task list, and a process with a
    pending SIGKILL can no longer fork, so nothing escapes."""

    def __init__(self, uid: int) -> None:
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:  # pragma: no cover - child
            os.close(w)
            try:
                if os.read(r, 1):
                    os.setgroups([])
                    os.setresgid(uid, uid, uid)
                    os.setresuid(uid, uid, uid)
                    os.kill(-1, signal.SIGKILL)
            finally:
                os._exit(0)
        os.close(r)
        self.pid, self.w, self.lock = pid, w, threading.Lock()

    def fire(self) -> None:
        with self.lock:
            if self.w is None:
                return
            try:
                os.write(self.w, b"x")
            except OSError:
                pass
            os.close(self.w)
            self.w = None
            os.waitpid(self.pid, 0)


def kill_uid(uid: int, reaper: Reaper | None = None, rounds: int = 2000) -> tuple[int, bool]:
    """SIGKILL every process of `uid` until none is left: (signalled, all stopped).

    The cgroup filesystem is read-only in the container, so freezing is not available; the
    reaper does the atomic kill and these passes catch stragglers and verify. Giving up is
    reported, not raised, so the grader can reject the command's author instead of erroring."""
    if uid == 0:
        raise ValueError("refusing to kill uid 0")
    if reaper is not None:
        reaper.fire()
    killed = 0
    for _ in range(rounds):
        pids = uid_pids(uid)
        if not pids:
            return killed, True
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except ProcessLookupError:
                pass
        time.sleep(0.005)
    return killed, not uid_pids(uid)


SHARED_SCRATCH = ("/tmp", "/dev/shm", "/home/runner")


def purge(uid: int) -> None:
    """Remove what `uid` left in shared scratch areas: only the tree persists between commands."""
    for top in SHARED_SCRATCH:
        try:
            entries = list(os.scandir(top))
        except OSError:
            continue
        for e in entries:
            try:
                if e.stat(follow_symlinks=False).st_uid != uid:
                    continue
                if e.is_dir(follow_symlinks=False):
                    shutil.rmtree(e.path)
                else:
                    os.unlink(e.path)
            except OSError:
                pass


def oom_kills() -> int:
    try:
        with open("/sys/fs/cgroup/memory.events") as f:
            for line in f:
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


class Capture(threading.Thread):
    def __init__(self, fd: int, cap: int) -> None:
        super().__init__(daemon=True)
        self.fd, self.cap = fd, cap
        self.data, self.total, self.sha = bytearray(), 0, hashlib.sha256()

    def run(self) -> None:
        while chunk := os.read(self.fd, 65536):
            self.total += len(chunk)
            self.sha.update(chunk)
            if len(self.data) < self.cap:
                self.data += chunk[: self.cap - len(self.data)]

    def text(self) -> str:
        return self.data.decode("utf-8", "replace")


def read_report(path: str) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        return {"error": f"cannot open ({e.strerror})"}
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            return {"error": "not a regular file"}
        if st.st_size > MAX_REPORT:
            return {"error": "too large"}
        data = f.read(MAX_REPORT)
    try:
        return summarize(data)
    except Exception as e:  # noqa: BLE001 - any parse failure is a bad report
        return {"error": f"unparseable ({type(e).__name__})"}


def private_dir(path: str, uid: int, mode: int) -> str:
    os.mkdir(path)
    os.chown(path, uid, uid)
    os.chmod(path, mode)
    return path


def run(spec: dict) -> dict:
    uid = spec["uid"]
    if uid == 0:
        raise ValueError("untrusted commands never run as root")
    scratch = private_dir(f"/tmp/swarm-{secrets.token_hex(16)}", 0, 0o711)
    env = {"PATH": PATH, "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1",
           **{k: os.environ[k] for k in ("PLAYWRIGHT_BROWSERS_PATH",) if k in os.environ},      # set by images/web
           "HOME": private_dir(f"{scratch}/home", uid, 0o700),
           "TMPDIR": private_dir(f"{scratch}/tmp", uid, 0o700), **spec.get("env", {})}
    report = None
    if spec.get("junit"):
        # root-owned, writable but not listable by others; created after all earlier commands
        report_dir = private_dir(f"{scratch}/{secrets.token_hex(16)}", 0, 0o733)
        report = f"{report_dir}/{secrets.token_hex(16)}.xml"
        env["PYTEST_ADDOPTS"] = f"--junitxml={report} " + env.get("PYTEST_ADDOPTS", "")
    oom_before = oom_kills()
    timed_out = threading.Event()

    stopped = [True]
    reaper = Reaper(uid)  # before any thread exists: forking a threaded process is unsafe

    def expire() -> None:
        timed_out.set()
        stopped[0] = kill_uid(uid, reaper)[1]

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        ["/bin/sh", "-c", spec["cmd"]], cwd=spec["cwd"], env=env, user=uid, group=uid,
        extra_groups=[], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, close_fds=True,
    )
    out, err = Capture(proc.stdout.fileno(), spec["cap"]), Capture(proc.stderr.fileno(), spec["cap"])
    out.start(), err.start()
    timer = threading.Timer(spec["timeout"], expire)
    timer.daemon = True
    timer.start()
    _, status, usage = os.wait4(proc.pid, 0)
    seconds = time.perf_counter() - t0
    timer.cancel()
    proc.returncode = os.waitstatus_to_exitcode(status)
    leftover = len(uid_pids(uid))
    stopped[0] = kill_uid(uid, reaper)[1] and stopped[0]
    purge(uid)
    out.join(10), err.join(10)
    result = {
        "exit_code": proc.returncode, "seconds": seconds, "max_rss_kb": usage.ru_maxrss,
        "timed_out": timed_out.is_set(), "oom_killed": oom_kills() > oom_before,
        "leftover": leftover, "unkillable": not stopped[0], "stdout": out.text(), "stderr": err.text(),
        "stdout_sha256": out.sha.hexdigest(), "stdout_bytes": out.total,
        "junit": read_report(report) if report else None,
    }
    shutil.rmtree(scratch, ignore_errors=True)
    return result


def main() -> None:
    spec = json.loads(sys.argv[1])
    if spec["op"] == "kill":
        killed, stopped = kill_uid(spec["uid"])
        print(json.dumps({"killed": killed, "stopped": stopped}))
    else:
        print(json.dumps(run(spec)))


if __name__ == "__main__":
    main()
