"""The files of an agent at work, read from its container (swarm.peek)."""
from __future__ import annotations

import json
import subprocess
import sys
from uuid import uuid4

import pytest

from swarm import peek
from swarm.peek_script import LARGEST
from swarm.sandbox import RUNNER_UID, SandboxSpec, tar_bytes
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_chats import new_chat, src  # noqa: F401 - src is a fixture
from tests.test_one_swarm import at_work, project  # noqa: F401 - project is a fixture

KEY = "sk-" + "a1B2" * 8


def git(repo, *args) -> bytes:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args], check=True, capture_output=True).stdout


@pytest.fixture
def repo(tmp_path):
    """As session._prepare leaves it, and then an agent worked in it."""
    r = tmp_path / "repo"
    (r / "src").mkdir(parents=True)
    for name, text in {"src/a.py": "x = 1\n", "old.py": "x\n", "same.py": "s\n", ".gitignore": "build/\n"}.items():
        (r / name).write_text(text)
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    (r / "src/a.py").write_text("x = 2\ny = 3\n")
    (r / "old.py").unlink()
    (r / "new file ü.txt").write_text("one\ntwo\n")
    for name in ("build/out.js", "node_modules/p/i.js", ".proof/test_x.py"):
        (r / name).parent.mkdir(parents=True)
        (r / name).write_text("no\n")
    (r / "HANDOFF.md").write_text("notes\n")
    return r


def look(repo, path="") -> dict:
    out = subprocess.run([sys.executable, "-I", "-c", peek.SCRIPT, path], cwd=repo, check=True, capture_output=True).stdout
    return peek.read(out, path)


def test_what_was_changed_so_far_also_after_a_commit(repo):
    want = [("new file ü.txt", 2, 0, False), ("old.py", 0, 1, True), ("src/a.py", 2, 1, False)]
    assert [tuple(f.values()) for f in look(repo)["files"]] == want and look(repo)["file"] is None
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "mine")
    assert [tuple(f.values()) for f in look(repo)["files"]] == want


def test_one_file_in_full_with_its_changes(repo):
    f = look(repo, "src/a.py")["file"]
    assert f["text"] == "x = 2\ny = 3\n" and "+y = 3" in f["diff"] and f["problem"] == ""
    f = look(repo, "new file ü.txt")["file"]
    assert (f["text"], f["diff"]) == ("one\ntwo\n", "")
    assert look(repo, "old.py")["file"]["problem"] == "this file was deleted"


@pytest.mark.parametrize("path", ["same.py", "../secret", "/etc/passwd", ".git/config", ".proof/test_x.py", "HANDOFF.md"])
def test_only_what_it_changed_in_the_project_is_shown(repo, path):
    (repo.parent / "secret").write_text("no")
    assert look(repo, path)["file"] == {"path": path, "text": "", "problem": "this file is not changed any more", "diff": ""}


def test_links_large_files_and_binary_ones_are_not_shown(repo):
    (repo.parent / "out").mkdir()
    (repo.parent / "out/login").write_text("token")
    (repo / "link").symlink_to(repo.parent / "out/login")
    (repo / "near").symlink_to("same.py")
    (repo / "bin").write_bytes(b"\0\1")
    (repo / "large").write_bytes(b"x" * (LARGEST + 1))
    said = {p: look(repo, p)["file"] for p in ("link", "near", "bin", "large")}
    assert all(f["text"] == "" and f["problem"] for f in said.values()) and "token" not in json.dumps(said)


def test_it_leaves_the_agents_git_alone_and_runs_nothing_of_it(repo):
    ran = repo.parent / "ran"
    for key in ("core.fsmonitor", "diff.external", "diff.x.textconv"):
        git(repo, "config", key, f"touch {ran}; false")
    (repo / ".gitattributes").write_text("*.py diff=x\n")
    before = (repo / ".git/index").read_bytes()
    assert "+y = 3" in look(repo, "src/a.py")["file"]["diff"]
    assert not ran.exists() and (repo / ".git/index").read_bytes() == before and not (repo / ".git/index.lock").exists()


def test_what_looks_like_a_key_is_blacked_out(repo):
    (repo / "src/a.py").write_text(f"KEY = '{KEY}'\n")
    f = look(repo, "src/a.py")["file"]
    assert KEY not in json.dumps(f) and "[hidden]" in f["text"] and "[hidden]" in f["diff"]


def test_an_answer_that_is_not_one_is_refused():
    class Docker:
        def __init__(self, *said):
            self.api, self.said = self, said

        def exec_create(self, *args, **kwargs):
            return {"Id": "1"}

        def exec_start(self, *args, **kwargs):
            return iter(self.said)
    for said in ([b""], [b"[]"], [b'{"files": 1}'], [b"x" * peek.MOST_BYTES, b"x"]):
        with pytest.raises(peek.Unseen):
            peek.looker(Docker(*said), str)(uuid4(), "")


def test_the_api_looks_only_into_the_container_of_an_agent_at_work(client, make_client, db, now, src):  # noqa: F811
    r = new_chat(client, "One").json()
    flint, d = at_work(db, r["id"], r["job_id"], now)
    url, asked = f"/agents/{flint.id}/files", []
    assert client.get(url).status_code == 404                   # this swarmd has no Docker

    def see(attempt, path):
        asked.append((attempt, path))
        if path == "busy":
            raise peek.Unseen("Its files cannot be read at the moment")
        return {"files": [], "more": 0, "file": None}
    app = make_client(look=see)
    assert app.get(url, params={"path": "a.py"}).json() == {"attempt_id": str(d.attempt_id), "files": [], "more": 0, "file": None}
    assert asked == [(d.attempt_id, "a.py")]
    assert app.get(url, params={"path": "busy"}).status_code == 409 and app.get(url, params={"path": "x" * 2_000}).status_code == 422
    boss, _ = at_work(db, r["id"], r["job_id"], now, role="reply")
    assert app.get(f"/agents/{boss.id}/files").status_code == 404 == app.get(f"/agents/{uuid4()}/files").status_code
    db.execute("UPDATE attempts SET state = 'lost'")
    assert app.get(url).status_code == 404 and len(asked) == 2


@pytest.mark.docker
def test_in_a_real_container_while_the_agent_works(sandbox, task_image):
    name = f"swarm-peek-test-{uuid4().hex[:8]}"
    handle = sandbox.create(SandboxSpec(image=task_image, name=name))
    try:
        sandbox.put_tree(handle, peek.FOLDER, tar_bytes({"a.py": b"x = 1\n"}), RUNNER_UID)
        made = sandbox.exec(handle, "git init -q -b main && git config user.name a && git config user.email a@a.invalid && git add -A && git commit -qm base "
                                    "&& printf 'x = 2\\n' > a.py", 30, workdir=peek.FOLDER)
        assert made.ok, made.stderr
        sandbox.root(handle, ["mkdir", "-m", "700", "/work/root-only"])
        sandbox.exec(handle, "ln -s /work/root-only/x l", 10, workdir=peek.FOLDER)
        see = peek.looker(sandbox.client, lambda _: handle)
        ex = sandbox.spawn(handle, "sleep 3; echo done", 30, "/work/root-only/result")
        got = see(uuid4(), "a.py")
        assert [f["path"] for f in got["files"]] == ["a.py", "l"] and got["file"]["text"] == "x = 2\n" and "-x = 1" in got["file"]["diff"]
        assert see(uuid4(), "l")["file"]["text"] == ""
        assert not sandbox.finished(ex)                         # the agent goes on
        while not sandbox.finished(ex):
            pass
        assert sandbox.spawn_result(handle, "/work/root-only/result").stdout.strip() == "done"
    finally:
        sandbox.destroy(handle)
    with pytest.raises(peek.Unseen):
        see(uuid4(), "")
