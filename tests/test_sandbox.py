import pytest

from swarm.sandbox import API_TIMEOUT_S, FSIZE_LIMIT, OUTPUT_CAP, Mount, SandboxError, SandboxSpec, tar_bytes

pytestmark = pytest.mark.docker


def _name(request, suffix=""):
    return f"swarm-test-{request.node.name}{suffix}"[:60].replace("[", "-").replace("]", "")


@pytest.fixture
def box(sandbox, task_image, request):
    name = _name(request)
    sandbox.destroy(name)
    handle = sandbox.create(SandboxSpec(image=task_image, name=name, memory="512m"))
    yield handle
    sandbox.destroy(handle)


def test_exec_and_files(sandbox, box):
    sandbox.put_files(box, "/work/w", {"dir/hello.txt": b"hi\n"})
    r = sandbox.exec(box, "cat dir/hello.txt && id -u && touch dir/new", timeout_s=10, workdir="/work/w")
    assert r.ok and r.stdout.split() == ["hi", "1000"]
    assert sandbox.read_file(box, "/work/w/dir/hello.txt") == b"hi\n"


def test_root_owned_tree_is_read_only_to_sandboxed_uids(sandbox, box):
    sandbox.put_files(box, "/work/ro", {"a/f.txt": b"x\n"}, uid=0)
    for uid in (1000, 1001):
        r = sandbox.exec(box, "cat a/f.txt; echo y > a/f.txt || echo denied; touch a/g || echo denied2",
                         10, "/work/ro", uid=uid)
        assert r.stdout.split() == ["x", "denied", "denied2"]


def test_nonzero_exit_and_stderr(sandbox, box):
    r = sandbox.exec(box, "echo oops >&2; exit 3", timeout_s=10)
    assert r.exit_code == 3 and "oops" in r.stderr and not r.ok


def test_timeout(sandbox, box):
    r = sandbox.exec(box, "sleep 30", timeout_s=1)
    assert r.timed_out and r.duration_s < 10 and not r.ok


def test_no_network(sandbox, box):
    r = sandbox.exec(box, "python -c \"import socket; socket.create_connection(('1.1.1.1', 53), 2)\"", timeout_s=15)
    assert not r.ok


def test_untrusted_env_is_fresh_and_isolated(sandbox, box):
    r = sandbox.exec(box, "echo $HOME $TMPDIR $PYTHONNOUSERSITE; ls -A $HOME | wc -l; touch $HOME/x", 10)
    home, tmp, nousersite, count = r.stdout.split()
    assert home.startswith("/tmp/swarm-") and tmp.startswith("/tmp/swarm-") and nousersite == "1"
    assert count == "0"
    again = sandbox.exec(box, "echo $HOME", 10).stdout.split()[0]
    assert again != home  # every command gets a new HOME


def test_i1_background_processes_do_not_survive_the_command(sandbox, box):
    r = sandbox.exec(box, "setsid sh -c 'sleep 1000' >/dev/null 2>&1 < /dev/null & echo started", 10)
    assert r.ok and r.leftover >= 1
    assert sandbox.exec(box, "pgrep -u 1000 sleep || echo none", 10).stdout.split() == ["none"]


def test_i1_orphan_holding_stdout_does_not_hang_exec(sandbox, box):
    r = sandbox.exec(box, "(sleep 1000 &) ; echo hi", 10)
    assert r.ok and r.stdout.strip() == "hi" and r.leftover >= 1 and r.duration_s < 5


def test_kill_uid(sandbox, box):
    sandbox.root(box, ["sh", "-c", "true"])
    assert sandbox.kill_uid(box, 1000) == 0
    with pytest.raises(SandboxError):
        sandbox.kill_uid(box, 0)


def test_i3_rootfs_read_only_and_ulimits(sandbox, box):
    r = sandbox.exec(box, "touch /usr/x 2>/dev/null || echo ro; ulimit -n; python3 -c "
                          "'import resource as r; print(r.getrlimit(r.RLIMIT_FSIZE)[0])'", 10)
    assert r.stdout.split() == ["ro", "1024", str(FSIZE_LIMIT)]
    with pytest.raises(SandboxError):
        sandbox.root(box, ["touch", "/usr/x"])  # read-only even for root
    host = sandbox.client.api.inspect_container(box)["HostConfig"]
    assert host["MemorySwap"] == host["Memory"] and host["ReadonlyRootfs"] and host["Init"]
    assert host["CapDrop"] == ["ALL"] and "no-new-privileges" in host["SecurityOpt"][0]


def test_i3_tmpfs_is_size_limited(sandbox, task_image, request):
    name = _name(request)
    sandbox.destroy(name)
    h = sandbox.create(SandboxSpec(image=task_image, name=name, tmp_size="16m"))
    try:
        r = sandbox.exec(h, "head -c 20000000 /dev/zero > $TMPDIR/big", 10)
        assert not r.ok and "No space" in r.stderr
    finally:
        sandbox.destroy(h)


def test_i4_output_is_capped_inside_the_container(sandbox, box):
    r = sandbox.exec(box, "head -c 5000000 /dev/zero | tr '\\0' x; head -c 5000000 /dev/zero >&2", 20)
    assert r.ok and len(r.stdout) == OUTPUT_CAP and len(r.stderr) <= OUTPUT_CAP
    assert sandbox.client.api.timeout == API_TIMEOUT_S


def test_oom_reported_separately_from_timeout(sandbox, box):
    r = sandbox.exec(box, "exec python3 -c \"b = b'x' * (900 * 1024 * 1024)\"", 30)
    assert r.oom_killed and not r.timed_out and r.exit_code == -9


def test_i7_failed_setup_raises(sandbox, box):
    with pytest.raises(SandboxError):
        sandbox.put_files(box, "/nonexistent/dir", {"a": b"1"})
    with pytest.raises(SandboxError):
        sandbox.put_files(box, "/work/x", {"a": b"1"})
        sandbox.put_files(box, "/work/x", {"a": b"1"})  # dest already exists


def test_read_only_mount(sandbox, task_image, tmp_path, request):
    (tmp_path / "secret.txt").write_text("s")
    tmp_path.chmod(0o755)       # on Linux the container's user is a stranger to this folder
    name = _name(request)
    sandbox.destroy(name)
    h = sandbox.create(SandboxSpec(image=task_image, name=name, mounts=(Mount(tmp_path, "/ro"),)))
    try:
        assert sandbox.exec(h, "cat /ro/secret.txt", 10).stdout == "s"
        assert not sandbox.exec(h, "echo x > /ro/new.txt", 10).ok
    finally:
        sandbox.destroy(h)


def test_sweep_removes_labelled_containers(sandbox, task_image, request):
    label = {"swarm.sweeptest": request.node.name}
    sandbox.create(SandboxSpec(image=task_image, name=_name(request), labels=label))
    assert sandbox.sweep(label) == 1
    assert sandbox.sweep(label) == 0


def test_sandbox_labels_go_on_every_container(sandbox, task_image, request):
    """swarmd's instance label (I3): set once on the sandbox, carried by every container it creates."""
    from swarm.sandbox import DockerSandbox

    mine = DockerSandbox(sandbox.client, labels={"swarm.instance": f"t-{request.node.name}"})
    name = _name(request)
    h = mine.create(SandboxSpec(image=task_image, name=name, labels={"swarm.role": "x"}))
    try:
        labels = sandbox.client.containers.get(h).labels
        assert labels["swarm"] == "1" and labels["swarm.role"] == "x"
        assert labels["swarm.instance"] == f"t-{request.node.name}"
        assert sandbox.sweep({"swarm.instance": "someone-else"}) == 0
        assert sandbox.sweep({"swarm.instance": f"t-{request.node.name}"}) == 1
    finally:
        sandbox.destroy(h)


def test_tar_bytes_is_deterministic():
    assert tar_bytes({"a": b"1", "b/c": b"2"}) == tar_bytes({"b/c": b"2", "a": b"1"})


IPC_PROBE = (
    "import ctypes, os\n"
    "c = ctypes.CDLL(None, use_errno=True); rt = ctypes.CDLL('librt.so.1', use_errno=True)\n"
    "print(c.shmget(0x5eed, 4096, 0o1666), c.msgget(0x5eed, 0o1666), c.semget(0x5eed, 1, 0o1666),\n"
    "      rt.mq_open(b'/swarmq', os.O_CREAT | os.O_RDWR, 0o666, None))\n"
)


def test_round2_c1_ipc_objects_cannot_be_created(sandbox, box):
    """SysV shm/msg/sem and POSIX mqueues outlive processes; with them a bench could cache
    results across runs (and uids). The IPC namespace is configured to allow none."""
    sandbox.put_files(box, "/work/p", {"ipc.py": IPC_PROBE.encode()})
    for uid in (1000, 1001):
        r = sandbox.exec(box, "python3 ipc.py", 20, "/work/p", uid=uid)
        assert r.ok and r.stdout.split() == ["-1", "-1", "-1", "-1"], r


def test_round2_m3_fork_bomb_is_stopped(sandbox, box):
    bomb = "python3 -c 'import os\nwhile True:\n    try:\n        os.fork()\n    except OSError:\n        pass'"
    r = sandbox.exec(box, bomb, 2)
    assert r.timed_out and not r.ok and not r.unkillable
    assert sandbox.exec(box, "pgrep -u 1000 python3 || echo none", 10).stdout.split() == ["none"]


def test_round2_m2_exit_code_is_polled_until_docker_records_it(monkeypatch):
    from types import SimpleNamespace

    from swarm import sandbox as sb
    states = iter([{"Running": True, "ExitCode": None}, {"Running": False, "ExitCode": None},
                   {"Running": False, "ExitCode": 0}])
    fake = SimpleNamespace(api=SimpleNamespace(exec_inspect=lambda _id: next(states)))
    assert sb.DockerSandbox(client=fake)._exit_code("x") == 0
    monkeypatch.setattr(sb, "EXEC_EXIT_WAIT_S", 0)
    stuck = SimpleNamespace(api=SimpleNamespace(exec_inspect=lambda _id: {"Running": True, "ExitCode": None}))
    assert sb.DockerSandbox(client=stuck)._exit_code("x") is None
