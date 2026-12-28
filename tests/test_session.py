"""swarm.session (package D): agent sessions in a hardened container, lease watcher, patch
collection. Docker tests use a fake agent (a shell script run as uid 1000) except one that runs
the real Claude Code CLI against a stand-in gateway on an internal network."""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from swarm import db as swarm_db
from swarm import activity, leases, scheduler, session as session_mod
from swarm.db import connect
from swarm.agents import AgentRun, build_run
from swarm.gate import build_candidate
from swarm.network import attach, ensure_internal_network, remove_network
from swarm.session import SessionResult, SessionSpec, run_session, workspace_patch
from tests.conftest import TEST_DATABASE_URL
from tests.task_factory import CALC_BUGGY, CALC_FIXED, HIDDEN_MARKER, bugfix_task, diff_for, git, make_repo
from tests.test_agents import FAKE_SERVER, agent_image  # noqa: F401 - fixture

CLAUDE_OK = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                        "modelUsage": {"m": {"inputTokens": 1, "outputTokens": 2}}})


# --- workspace_patch (host only) -------------------------------------------------------------


def collected(repo, commit, entries: dict[str, bytes | tuple]) -> io.BytesIO:
    """What the collector says of a workspace with these files.
    name -> content | ("sym", target) | ("link", name) | ("x", mode, content) | ("fifo", "")"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp, "work")
        for name, spec in entries.items():
            to = root / name
            to.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(spec, bytes):
                to.write_bytes(spec)
            elif spec[0] == "sym":
                to.symlink_to(spec[1])
            elif spec[0] == "link":
                os.link(root / spec[1], to)
            elif spec[0] == "fifo":
                os.mkfifo(to)
            else:
                to.write_bytes(spec[2])
                to.chmod(spec[1])
        Path(tmp, "base").write_bytes(session_mod.manifest(repo, commit))
        r = subprocess.run([sys.executable, "-I", "-c", session_mod.COLLECT, str(root), f"{tmp}/base"],
                           capture_output=True, check=True)
        return io.BytesIO(r.stdout)


@pytest.fixture
def base_repo(tmp_path):
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"src/calc.py": CALC_BUGGY, "src/old.py": "old\n", "README": "r\n"})
    return repo, commit


def _tree(repo, commit, patch):
    gate = build_candidate(repo, commit, patch, ("**",), ())
    assert gate.ok, gate.reason
    with tarfile.open(fileobj=io.BytesIO(gate.archive)) as t:
        files = {m.name: (m.mode, t.extractfile(m).read()) for m in t if m.isfile()}
        links = {m.name: m.linkname for m in t if m.issym()}
    return gate, files, links


def test_workspace_patch_round_trips_through_the_gate(base_repo):
    repo, commit = base_repo
    tree = collected(repo, commit, {
        "./src/calc.py": CALC_FIXED.encode(),
        "./src/new.bin": bytes(range(256)) * 4,
        "./src/run.sh": ("x", 0o755, b"#!/bin/sh\n"),
        "./src/hard": ("link", "./src/calc.py"),
        "./src/fifo": ("fifo", ""),
        "./README": b"r\n",
        "./outside.txt": b"not allowed but collected\n",
        "./HANDOFF.md": "notes \u2713\n".encode(),
        "./.git/config": b"[core]\n",
        "./sub/.git/HEAD": b"x",
    })
    patch, handoff = workspace_patch(repo, commit, tree)
    assert handoff == "notes \u2713\n"
    assert b"HANDOFF" not in patch and b".git" not in patch
    gate, files, links = _tree(repo, commit, patch)
    status = {c.path: c.status for c in gate.changes}
    assert status == {"src/calc.py": "M", "src/new.bin": "A", "src/run.sh": "A",
                      "src/hard": "A", "outside.txt": "A", "src/old.py": "D"}
    assert files["src/calc.py"][1] == files["src/hard"][1] == CALC_FIXED.encode()
    assert files["src/new.bin"][1] == bytes(range(256)) * 4
    assert files["src/run.sh"][0] == 0o755 and files["src/calc.py"][0] == 0o644
    assert links == {}
    assert git(repo, "status", "--porcelain") == ""  # task repo untouched


def test_workspace_symlinks_are_collected_and_left_to_the_gate(base_repo):
    repo, commit = base_repo
    tree = collected(repo, commit, {"src/calc.py": CALC_BUGGY.encode(), "src/old.py": b"old\n", "README": b"r\n",
                 "src/link": ("sym", "/etc/passwd")})
    patch, _ = workspace_patch(repo, commit, tree)
    assert b"new file mode 120000" in patch and b"/etc/passwd" in patch
    gate = build_candidate(repo, commit, patch, ("**",), ())
    assert gate.verdict == "rejected:gate" and "120000" in gate.reason


def test_workspace_patch_unchanged_tree_is_empty_and_missing_handoff_is_blank(base_repo):
    repo, commit = base_repo
    tree = collected(repo, commit, {"src/calc.py": CALC_BUGGY.encode(), "src/old.py": b"old\n", "README": b"r\n",
                 "HANDOFF.md": ("sym", "/etc/passwd")})
    assert workspace_patch(repo, commit, tree) == (b"", "")


CACHES = {
    ".pytest_cache/.gitignore": b"*\n",
    ".pytest_cache/v/cache/nodeids": b"[]",
    "src/__pycache__/calc.cpython-312.pyc": b"\x00\x01",
}


def test_tool_caches_do_not_make_a_good_patch_fail_the_gate(base_repo):
    repo, commit = base_repo
    tree = collected(repo, commit, {"src/calc.py": CALC_FIXED.encode(), "src/old.py": b"old\n", "README": b"r\n", **CACHES})
    patch, _ = workspace_patch(repo, commit, tree)
    gate = build_candidate(repo, commit, patch, ("src/**",), ())
    assert gate.ok, gate.reason
    assert [c.path for c in gate.changes] == ["src/calc.py"]


def test_installed_packages_do_not_make_a_good_patch_too_large(tmp_path):
    """`npm install` to try the project once cost four good results: 35 MB each."""
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"package.json": "{}\n", "lib/node_modules/ours/a.js": "1\n"})
    tree = collected(repo, commit, {"package.json": b"{ }\n", "lib/node_modules/ours/a.js": b"2\n", "node_modules": b"a file\n",
                                    "web/node_modules/x/i.js": b"x", ".venv/bin/python": ("x", 0o755, b"x")})
    patch, _ = workspace_patch(repo, commit, tree)
    gate = build_candidate(repo, commit, patch, ("**",), ())
    assert [c.path for c in gate.changes] == ["lib/node_modules/ours/a.js", "node_modules", "package.json"]


@pytest.mark.parametrize("path", ["notes.txt", ".pytest_cache_x/a", "__pycache__", "calc.pyc"])
def test_everything_else_outside_the_allowed_paths_is_still_rejected(base_repo, path):
    repo, commit = base_repo
    tree = collected(repo, commit, {"src/calc.py": CALC_FIXED.encode(), "src/old.py": b"old\n", "README": b"r\n", path: b"x\n"})
    patch, _ = workspace_patch(repo, commit, tree)
    gate = build_candidate(repo, commit, patch, ("src/**",), ())
    assert gate.verdict == "rejected:gate" and path in gate.reason


def test_cache_files_the_base_tracks_are_compared_like_any_other(tmp_path):
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"a.py": "a\n", "__pycache__/kept": "1\n", "__pycache__/edited": "1\n"})
    tree = collected(repo, commit, {"a.py": b"a\n", "__pycache__/kept": b"1\n", "__pycache__/edited": b"2\n", "__pycache__/new": b"3\n"})
    patch, _ = workspace_patch(repo, commit, tree)
    gate = build_candidate(repo, commit, patch, ("**",), ())
    assert {c.path: c.status for c in gate.changes} == {"__pycache__/edited": "M"}


def test_only_what_is_different_leaves_the_container(tmp_path):
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"same.txt": "s\n", "edited": "1\n", "gone": "g\n", "folder/a": "a\n", "file": "f\n",
                              "caf\u00e9 \"q\".txt": "same\n", "HANDOFF.md": "from the project\n"})
    out = collected(repo, commit, {
        "same.txt": b"s\n", "edited": b"2\n", "folder": b"a file now\n", "file/inside": b"a folder now\n",
        "caf\u00e9 \"q\".txt": b"same\n", "new line\n": b"n\n", "run": ("x", 0o755, b"r\n"),
        "link": ("sym", "folder"), "HANDOFF.md": b"from the project\n"})
    with tarfile.open(fileobj=out) as t:
        assert set(t.getnames()) == {"gone", "edited", "folder", "file/inside", "new line\n", "run", "link", "HANDOFF.md"}
    out.seek(0)
    patch, handoff = workspace_patch(repo, commit, out)
    assert handoff == "from the project\n" and b"HANDOFF" not in patch
    (tmp_path / "p").write_bytes(patch)
    git(repo, "apply", "--index", str(tmp_path / "p"))
    assert set(git(repo, "-c", "core.quotepath=off", "ls-files", "-z").split("\0")) - {""} == {
        "same.txt", "edited", "folder", "file/inside", "caf\u00e9 \"q\".txt", "new line\n", "run", "link", "HANDOFF.md"}


def test_workspace_patch_is_relative_to_base_including_parent_changes(base_repo):
    repo, commit = base_repo
    parent = diff_for(repo, {"src/parent.py": "p = 1\n"})
    tree = collected(repo, commit, {"src/calc.py": CALC_FIXED.encode(), "src/old.py": b"old\n", "README": b"r\n",
                 "src/parent.py": b"p = 1\n"})
    patch, _ = workspace_patch(repo, commit, tree)
    assert build_candidate(repo, commit, parent, ("**",), ()).ok
    gate, files, _ = _tree(repo, commit, patch)
    assert {c.path for c in gate.changes} == {"src/calc.py", "src/parent.py"}


# --- docker sessions -------------------------------------------------------------------------


@pytest.fixture
def now():
    """Real time: the lease checks compare against the database's stored timestamps."""
    return datetime.now(timezone.utc)


def realclock():
    return datetime.now(timezone.utc)


@pytest.fixture
def attempt(db, make_job, now):
    job = make_job()
    task_id = db.execute("SELECT id FROM tasks WHERE job_id = %s", (job,)).fetchone()["id"]
    return scheduler.dispatch(db, task_id, supplier="anthropic", hold_micros=100_000, now=now)


@pytest.fixture
def task(tmp_path, task_image):
    return bugfix_task(tmp_path, task_image)


def fake_run(script: str, files: dict[str, bytes] | None = None, env: dict[str, str] | None = None) -> AgentRun:
    return AgentRun(argv=["sh", "-c", script], env={"HOME": "/home/runner", **(env or {})},
                    files=files or {}, output_path="/work/cli-output.json")


def spec_for(task, attempt, run, parent=b"", handoff="start notes\n", network="none", **kw) -> SessionSpec:
    return SessionSpec(task=task[0], parent_patch=parent, handoff=handoff, run=run,
                       attempt_id=attempt.attempt_id, network=network,
                       session_timeout_s=kw.pop("session_timeout_s", 60), **kw)


def session(sandbox, image, spec, **kw) -> SessionResult:
    name = f"swarm-pkgd-test-{uuid4().hex[:8]}"
    try:
        return run_session(sandbox, TEST_DATABASE_URL, spec, realclock, image=image, name=name,
                           poll_s=kw.pop("poll_s", 0.5), **kw)
    finally:
        left = sandbox.client.containers.list(all=True, filters={"label": f"swarm.attempt={spec.attempt_id}"})
        assert left == [], "session container left behind"


COMPLETE = rf"""
set -e
ok() {{ "$@" || {{ echo "check failed: $*" >&2; exit 3; }}; }}
no() {{ if "$@"; then echo "must fail: $*" >&2; exit 4; fi; }}
ok test "$(id -u)" = 1000
ok test "$(pwd)" = /work/repo
ok test "$HOME" = /home/runner
# clean, committed workspace with the parent patch and the handoff
ok test -z "$(git status --porcelain)"
ok test "$(git rev-list --count HEAD)" = 1
ok test "$(cat src/parent.py)" = "p = 1"
ok test "$(cat HANDOFF.md)" = "start notes"
# config files from run.files: owned by the agent, private
ok test "$(stat -c '%u %a' $HOME/.codex/auth.json)" = "1000 600"
ok test "$(cat $HOME/.codex/auth.json)" = AUTH
ok test "$(stat -c '%u %a' $HOME/.codex)" = "1000 700"
# nothing it should not see or touch: hidden tests, the watcher's state, /work itself, the rootfs
no grep -rqs {HIDDEN_MARKER} /work /home /tmp /opt /srv /mnt /root /run /etc /var
no ls /tmp/swarm-session
no touch /work/x
no touch /usr/x
# the work
printf 'def add(a, b):\n    return a + b\n' > src/calc.py
printf '\000\001\002\377' > src/blob.bin
git rm -q tests/__init__.py
echo outside > notes.txt
git add -A
git commit -qm "agent commits do not matter"
printf 'handoff v2\n' > HANDOFF.md
echo '{CLAUDE_OK}'
"""


@pytest.mark.docker
def test_session_completes_and_collects_patch_against_base(sandbox, agent_image, task, attempt):  # noqa: F811
    t, repo = task
    parent = diff_for(repo, {"src/parent.py": "p = 1\n"})
    run = fake_run(COMPLETE, files={"/home/runner/.codex/auth.json": b"AUTH"})
    result = session(sandbox, agent_image, spec_for(task, attempt, run, parent=parent))
    assert (result.ended_by, result.exit_code) == ("completed", 0), result
    assert result.cli.ok and result.cli.summary == "done"
    assert result.handoff == "handoff v2\n"
    assert b"HANDOFF" not in result.patch
    gate = build_candidate(repo, t.base_commit, result.patch, ("**",), ())
    assert gate.ok, gate.reason
    assert {c.path: c.status for c in gate.changes} == {
        "src/parent.py": "A", "src/calc.py": "M", "src/blob.bin": "A", "tests/__init__.py": "D",
        "notes.txt": "A"}
    with tarfile.open(fileobj=io.BytesIO(gate.archive)) as tar:
        assert tar.extractfile("src/blob.bin").read() == b"\x00\x01\x02\xff"
        assert tar.extractfile("src/calc.py").read() == CALC_FIXED.encode()
    # the grader's own gate then rejects the out-of-bounds files
    assert build_candidate(repo, t.base_commit, result.patch, t.allowed_paths, t.protected).verdict == "rejected:gate"


@pytest.mark.docker
def test_steps_are_seen_while_the_agent_works(sandbox, agent_image, task, attempt, db):  # noqa: F811
    line = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the code."}]}})
    seen = []

    def watch():
        with connect(TEST_DATABASE_URL) as conn:
            for _ in range(100):
                if activity.of_attempts(conn, [attempt.attempt_id]):
                    row = conn.execute("SELECT state FROM attempts WHERE id = %s", (attempt.attempt_id,)).fetchone()
                    return seen.append((row["state"], ended.is_set()))
                time.sleep(0.1)
    ended = threading.Event()
    t = threading.Thread(target=watch)
    t.start()
    r = session(sandbox, agent_image, spec_for(task, attempt, fake_run(f"echo {shlex.quote(line)}; sleep 6")))
    ended.set()
    t.join()
    assert r.ended_by == "completed" and seen == [("running", False)]


@pytest.mark.docker
def test_session_timeout(sandbox, agent_image, task, attempt):  # noqa: F811
    run = fake_run(f"echo partial > src/partial.py; echo '{CLAUDE_OK}'; sleep 1000")
    result = session(sandbox, agent_image, spec_for(task, attempt, run, session_timeout_s=3))
    assert result.ended_by == "timeout" and result.exit_code == -9
    assert result.duration_s < 20
    assert b"src/partial.py" in result.patch and result.cli.ok   # output so far is still collected


@pytest.mark.docker
def test_cli_timeout_wrapper_exit_124_is_a_timeout(sandbox, agent_image, task, attempt):  # noqa: F811
    run = AgentRun(argv=["timeout", "--kill-after=30", "1", "sleep", "100"], env={}, files={},
                   output_path="/work/cli-output.json")
    result = session(sandbox, agent_image, spec_for(task, attempt, run))
    assert (result.ended_by, result.exit_code) == ("timeout", 124)
    assert not result.cli.ok and result.patch == b""


@pytest.mark.docker
def test_idle_session_is_stopped(sandbox, agent_image, task, attempt):  # noqa: F811
    result = session(sandbox, agent_image, spec_for(task, attempt, fake_run("sleep 1000"), idle_timeout_s=2))
    assert result.ended_by == "idle" and result.duration_s < 20
    assert result.handoff == "start notes\n" and result.patch == b""


@pytest.mark.docker
def test_gateway_progress_keeps_an_unchanged_workspace_alive(sandbox, agent_image, task, attempt):  # noqa: F811
    stop = threading.Event()

    def gateway():
        conn = swarm_db.connect(TEST_DATABASE_URL)
        while not stop.wait(0.3):
            leases.record_progress(conn, attempt.attempt_id, realclock())
        conn.close()

    th = threading.Thread(target=gateway)
    th.start()
    try:
        result = session(sandbox, agent_image,
                         spec_for(task, attempt, fake_run(f"sleep 4; echo '{CLAUDE_OK}'"), idle_timeout_s=2))
    finally:
        stop.set()
        th.join()
    assert result.ended_by == "completed" and result.cli.ok


@pytest.mark.docker
def test_workspace_changes_renew_the_lease(sandbox, agent_image, task, attempt, db):  # noqa: F811
    before = db.execute("SELECT lease_expires_at FROM attempts WHERE id = %s",
                        (attempt.attempt_id,)).fetchone()["lease_expires_at"]
    script = f"for i in 1 2 3 4 5 6 7 8 9 10; do echo $i > src/tick.py; sleep 0.4; done; echo '{CLAUDE_OK}'"
    result = session(sandbox, agent_image, spec_for(task, attempt, fake_run(script), idle_timeout_s=2))
    after = db.execute("SELECT lease_expires_at FROM attempts WHERE id = %s",
                       (attempt.attempt_id,)).fetchone()["lease_expires_at"]
    assert result.ended_by == "completed"
    assert (after - before).total_seconds() >= 3


@pytest.mark.docker
def test_fenced_attempt_loses_its_lease_mid_run(sandbox, agent_image, task, attempt):  # noqa: F811
    label = {"label": f"swarm.attempt={attempt.attempt_id}"}

    def fence():        # once the agent has written something, however long the start took
        end = time.monotonic() + 60
        while time.monotonic() < end and not any(
                c.exec_run(["test", "-s", "/work/repo/src/tick.py"]).exit_code == 0
                for c in sandbox.client.containers.list(filters=label)):
            time.sleep(0.1)
        conn = swarm_db.connect(TEST_DATABASE_URL)
        leases.fence(conn, attempt.attempt_id, "test")
        conn.close()

    watcher = threading.Thread(target=fence)
    watcher.start()
    script = "while true; do date +%s%N > src/tick.py; sleep 0.2; done"
    try:
        result = session(sandbox, agent_image, spec_for(task, attempt, fake_run(script)))
    finally:
        watcher.join()
    assert result.ended_by == "lease_lost" and result.duration_s < 20
    assert b"src/tick.py" in result.patch and not result.cli.ok


@pytest.mark.docker
def test_lost_lease_before_start_never_runs_the_agent(sandbox, agent_image, task, attempt, db):  # noqa: F811
    leases.fence(db, attempt.attempt_id, "test")
    result = session(sandbox, agent_image, spec_for(task, attempt, fake_run("echo ran > src/ran.py")))
    assert result.ended_by == "lease_lost" and result.patch == b""


@pytest.mark.docker
def test_container_is_destroyed_when_collection_fails(sandbox, agent_image, task, attempt, monkeypatch):  # noqa: F811
    def boom(*a, **kw):
        raise RuntimeError("collection failed")

    monkeypatch.setattr(session_mod, "workspace_patch", boom)
    with pytest.raises(RuntimeError, match="collection failed"):
        session(sandbox, agent_image, spec_for(task, attempt, fake_run("true")))


def test_bad_specs_are_rejected_before_any_container(task, attempt):
    with pytest.raises(ValueError, match="output_path"):
        run_session(None, TEST_DATABASE_URL, spec_for(task, attempt, AgentRun(["true"], {}, {}, "/work/repo/out")))
    with pytest.raises(ValueError, match="run.files"):
        run_session(None, TEST_DATABASE_URL, spec_for(task, attempt, fake_run("true", files={"/etc/x": b""})))
    with pytest.raises(ValueError, match="parent patch"):
        run_session(None, TEST_DATABASE_URL, spec_for(task, attempt, fake_run("true"), parent=b"garbage\n"))


# --- the real Claude Code CLI ----------------------------------------------------------------


@pytest.fixture
def internal_gateway(sandbox, task_image):
    """A stand-in gateway (package C's fake provider) on a fresh internal network as `gateway`."""
    client = sandbox.client
    net = ensure_internal_network(client, f"swarm-pkgd-test-int-{uuid4().hex[:8]}")
    fake = client.containers.run(task_image, ["python3", "-u", "-c", FAKE_SERVER.replace("8080", "8787")],
                                 name=f"swarm-pkgd-test-gw-{uuid4().hex[:8]}", detach=True,
                                 labels={"swarm": "1"}, network=net)
    try:
        attach(client, net, fake.name, ["gateway"])
        deadline = time.monotonic() + 20
        probe = ["python3", "-c", "import socket; socket.create_connection(('127.0.0.1', 8787))"]
        while fake.exec_run(probe).exit_code != 0:
            assert time.monotonic() < deadline, fake.logs().decode()
            time.sleep(0.2)
        yield net, lambda: [json.loads(ln) for ln in fake.logs(stderr=False).decode().splitlines()
                            if ln.startswith("{")]
    finally:
        fake.remove(force=True)
        remove_network(client, net)


@pytest.mark.docker
def test_real_claude_cli_session_through_internal_gateway(sandbox, agent_image, task, attempt,  # noqa: F811
                                                          internal_gateway):
    net, seen = internal_gateway
    run = build_run("claude", "api", "say done", "claude-sonnet-4-5", gateway_url="http://gateway:8787",
                    lease_token=attempt.token, owner_token=None, timeout_s=120, max_turns=3)
    result = session(sandbox, agent_image, spec_for(task, attempt, run, network=net, session_timeout_s=150))
    assert (result.ended_by, result.exit_code) == ("completed", 0), result
    assert result.cli.ok and result.cli.summary == "done"
    assert set(result.cli.usage_by_model) == {"claude-sonnet-4-5"}
    reqs = seen()
    assert reqs and all(r["headers"]["authorization"] == f"Bearer {attempt.token}" for r in reqs)
    assert result.patch == b"" and result.handoff == "start notes\n"


@pytest.fixture
def login_volume(sandbox, agent_image):  # noqa: F811
    """A prepared, empty login volume (dummy logins only); removed afterwards."""
    import subprocess

    from swarm.logins import prepare_argv

    name = f"swarm-login-test-{uuid4().hex[:8]}"
    subprocess.run(prepare_argv(name, agent_image), check=True, capture_output=True)
    yield name
    sandbox.client.volumes.get(name).remove(force=True)


def test_login_volume_is_the_only_thing_sessions_share(sandbox, agent_image, task, attempt, login_volume):  # noqa: F811
    """The real CLIs find a login in the volume; what a session writes to its own config is gone."""
    from swarm.logins import logged_in

    client = sandbox.client
    assert not logged_in(client, "claude", login_volume, agent_image)
    assert not logged_in(client, "codex", login_volume, agent_image)
    dummy = json.dumps({"claudeAiOauth": {"accessToken": "dummy", "refreshToken": "dummy", "expiresAt": 4102444800000,
                                          "scopes": ["user:inference"], "subscriptionType": "max"}})
    script = f"""
        set -e
        printf %s {shlex.quote(dummy)} > /login/.credentials.json
        echo sk-dummy | codex login --with-api-key
        test -L "$HOME/.codex/auth.json"; test -s /login/auth.json
        claude auth status | grep '"loggedIn": true'
        mkdir -p "$HOME/.claude"; echo mine > "$HOME/.claude/CLAUDE.md"
        echo fine > src/result.txt"""
    kw = dict(gateway_url=None, lease_token=None, owner_token=None, timeout_s=60, max_turns=5, login=True)
    codex, claude = (build_run(a, "owner_subscription", "p", "m", **kw) for a in ("codex", "claude"))
    run = AgentRun(["sh", "-c", script], {**claude.env, **codex.env}, codex.files, "/work/cli-output.json", codex.links)
    r = session(sandbox, agent_image, spec_for(task, attempt, run, login_volume=login_volume))
    assert (r.ended_by, r.exit_code) == ("completed", 0) and b"fine" in r.patch, r
    assert logged_in(client, "claude", login_volume, agent_image) and logged_in(client, "codex", login_volume, agent_image)
    left = client.containers.run(agent_image, ["-c", "ls -A /login"], entrypoint="sh", remove=True, user="1000",
                                 network_mode="none", volumes={login_volume: {"bind": "/login", "mode": "ro"}})
    assert set(left.decode().split()) <= {".credentials.json", "auth.json", "auth.json.lock"}, left


FAKE_SIGN_IN = """
const http = require('http'), b = o => Buffer.from(JSON.stringify(o)).toString('base64url');
const jwt = [b({alg: 'none', typ: 'JWT'}), b({email: 'x@example.test', exp: 4102444800, 'https://api.openai.com/auth':
  {chatgpt_plan_type: 'plus', chatgpt_account_id: 'acc-test', chatgpt_user_id: 'u-test'}}), b('sig')].join('.');
http.createServer((q, r) => { q.resume(); q.on('end', () => {
  r.setHeader('content-type', 'application/json');
  r.end(JSON.stringify(q.url.includes('usercode')
    ? {device_auth_id: 'dev-1', user_code: 'TEST-CODE', interval: '1', expires_at: '2100-01-01T00:00:00Z'}
    : q.url.includes('deviceauth/token') ? {authorization_code: 'c', code_challenge: 'c', code_verifier: 'v'}
    : {id_token: jwt, access_token: jwt, refresh_token: 'refresh-test'})); }); }).listen(9999, '127.0.0.1');
"""


def test_a_codex_device_sign_in_stays_in_the_volume(sandbox, agent_image, login_volume):  # noqa: F811
    """Codex removes auth.json, our link into the volume, before it saves a new login. Also when signing in again."""
    from swarm.logins import logged_in, login_argv

    for _ in range(2):
        argv = login_argv("codex", login_volume, agent_image)
        assert "codex login --device-auth" in argv[-1]
        script = argv[-1].replace("--device-auth", "--device-auth --experimental_issuer http://127.0.0.1:9999")
        argv = [a for a in argv[:-1] if a != "-it"] + [f"node -e {shlex.quote(FAKE_SIGN_IN)} & sleep 1; {script}"]
        argv[2:2] = ["--network", "none"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and "Successfully logged in" in r.stdout + r.stderr, r
        assert logged_in(sandbox.client, "codex", login_volume, agent_image)
