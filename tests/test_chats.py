"""Typed tasks: the private copy of a project, and the chat API (no containers here)."""
from __future__ import annotations

import io
import subprocess
import zipfile
from uuid import UUID, uuid4

import pytest

from swarm import chats, gate, jobs, store
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.tasks import load_task
from swarm.views import BaselineRecord
from tests.task_factory import GIT_ENV, diff_for, git, make_repo
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401


def files(repo, commit="HEAD") -> set[str]:
    return set(git(repo, "ls-tree", "-r", "--name-only", commit).splitlines())


# ---- the private copy ----

def test_empty_project(tmp_path):
    assert chats.make_repo(tmp_path / "c" / "repo", None) == 0
    assert files(tmp_path / "c" / "repo") == set()


def test_copy_of_a_git_folder_leaves_out_ignored_and_secret_files(tmp_path):
    src = tmp_path / "src"
    make_repo(src, {"a.py": "1\n", ".gitignore": "build/\n", "gone.py": "x"})
    (src / "a.py").write_text("2\n")                     # not committed yet: the current state counts
    (src / "gone.py").unlink()
    (src / "new file.py").write_text("n")
    for name in ("build/out.bin", ".env", ".env.example", "deploy/server.pem", "node_modules/x/i.js"):
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text("secret")
    before = git(src, "status", "--porcelain")
    repo = tmp_path / "repo"
    assert chats.make_repo(repo, src) == 2
    assert files(repo) == {"a.py", ".gitignore", "new file.py", ".env.example"}
    assert git(repo, "show", "HEAD:a.py") == "2"
    assert git(src, "status", "--porcelain") == before
    assert git(repo, "log", "--format=%ae") == "swarm@localhost"


def test_copy_of_a_plain_folder_keeps_links_as_links(tmp_path):
    src = tmp_path / "src"
    (src / "pkg" / "__pycache__").mkdir(parents=True)
    (src / "pkg" / "m.py").write_text("m")
    (src / "pkg" / "__pycache__" / "m.pyc").write_text("c")
    (src / "id_rsa").write_text("k")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "private.txt").write_text("p")
    (src / "link").symlink_to(tmp_path / "outside")
    (src / "file-link").symlink_to(tmp_path / "outside" / "private.txt")
    repo = tmp_path / "repo"
    assert chats.make_repo(repo, src) == 1
    assert files(repo) == {"pkg/m.py", "link", "file-link"}
    assert git(repo, "ls-tree", "HEAD", "link", "file-link").count("120000") == 2


def test_a_folder_its_repository_ignores_is_still_copied(tmp_path):
    make_repo(tmp_path / "r", {".gitignore": "scratch/\n"})
    (tmp_path / "r" / "scratch").mkdir()
    (tmp_path / "r" / "scratch" / "a.txt").write_text("a")
    chats.make_repo(tmp_path / "repo", tmp_path / "r" / "scratch")
    assert files(tmp_path / "repo") == {"a.txt"}


def test_too_large_folders_are_refused_and_leave_nothing(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    for i in range(4):
        (src / f"{i}.txt").write_text("x" * 100)
    (tmp_path / "c").mkdir()
    monkeypatch.setattr(chats, "MAX_BYTES", 250)
    with pytest.raises(chats.ChatError, match="larger"):
        chats.make_repo(tmp_path / "c" / "repo", src)
    monkeypatch.setattr(chats, "MAX_FILES", 3)
    with pytest.raises(chats.ChatError, match="more than 3 files"):
        chats.make_repo(tmp_path / "c" / "repo", src)
    assert list((tmp_path / "c").iterdir()) == []


def test_commit_patch_and_task_folder(tmp_path):
    repo = tmp_path / "c" / "repo"
    chats.make_repo(repo, None)
    base = git(repo, "rev-parse", "HEAD")
    patch = diff_for(repo, {"hello.py": "print('hi')\n"})
    new = chats.commit_patch(repo, base, patch)
    assert files(repo, new) == {"hello.py"} and git(repo, "rev-parse", f"{new}^") == base
    root = tmp_path / "c" / "tasks" / "1" / "say-hi"
    chats.write_task(root, new, "Say hi")
    t = load_task(root)
    assert (t.kind, t.name, t.checks.hidden_tests, t.base_commit) == ("open", "say-hi", "", new)
    assert gate.build_candidate(root / t.repo, new, b"", t.allowed_paths, t.protected).ok


def test_names():
    assert chats.slug("Write a CLI that counts words, please, in Rust") == "write-a-cli-that-counts-words"
    assert chats.slug("为什么?") == "task"
    assert chats.title_of("\n  Fix it \nmore") == "Fix it"
    assert len(chats.title_of("x" * 300)) == chats.TITLE_CHARS


def test_prompt_keeps_the_latest_history():
    said = [{"text": f"message {i} " + "x" * 1400, "ended": "It was done.", "answer": "y" * 1400} for i in range(5)]
    p = chats.build_prompt("Now this", said)
    assert p.rstrip().endswith("Now this") and "message 4" in p and "message 0" not in p and "left out" in p
    assert p.index("message 3") < p.index("message 4")
    assert chats.build_prompt(" Do it ", []) == "Do it\n"


# ---- the API ----

@pytest.fixture
def src(client):  # noqa: F811
    """A connected source, so messages can start jobs."""
    r = client.post("/sources", json={"kind": "api", "agent": "claude", "name": "claude-api"})
    assert r.status_code == 200, r.text


def new_chat(client, text="Write hello.py", **kw):  # noqa: F811
    return client.post("/chats", json={"id": str(uuid4()), "text": text, **kw})


def finish(db, home, job_id, now, patch: bytes | None, outcome, summary="Wrote it."):  # noqa: F811
    """Take the job through one session and close it."""
    jid, objects = UUID(job_id), ObjectStore(home / "objects")
    store.record_baseline(db, jid, BaselineRecord(True, 0.1, 0))
    a = dispatch(db, jobs.add_task(db, jid, "explore", source="claude-api"), "anthropic", 100_000, now)
    digest = objects.put(patch) if patch else None
    if digest:
        store.put_artifact(db, jid, digest, "patch", [], a.attempt_id)
    store.finish_session(db, a.attempt_id, a.epoch, None, digest, None,
                         {"ended_by": "completed", "cli_ok": True, "summary": summary}, now)
    if digest:
        store.record_evidence(db, jid, digest, "screen", "pass",
                              {"visible": {"executed": 0, "tested": False}}, "ev")
        store.set_state(db, jid, "open", "grading")
        store.open_grade_task(db, jid, digest)
    db.execute("UPDATE jobs SET state = 'closed', outcome = %s WHERE id = %s", (outcome, jid))
    return digest


def test_chat_from_first_message_to_follow_up(client, db, home, now, src, tmp_path):  # noqa: F811
    project = tmp_path / "mine"
    make_repo(project, {"app.py": "x = 1\n", ".env": "K=1"})
    r = new_chat(client, "Add a greeting\nplease", folder=str(project))
    assert r.status_code == 200, r.text
    cid, job = r.json()["id"], r.json()["job_id"]
    d = client.get(f"/jobs/{job}/detail").json()
    assert (d["kind"], d["name"], d["goal"], d["chat_id"]) == ("open", "add-a-greeting-please", "Add a greeting\nplease", cid)
    assert (d["strategy"], d["max_sessions"]) == ("adaptive_swarm", 8)

    listed = client.get("/chats").json()["chats"]
    assert [(c["id"], c["title"], c["left_out"], c["working"]) for c in listed] == [(cid, "Add a greeting", 1, True)]
    busy = client.post(f"/chats/{cid}/messages", json={"text": "and more"})
    assert busy.status_code == 409 and "still working" in busy.json()["detail"]

    patch = diff_for(home.resolve() / "chats" / cid / "repo", {"greet.py": "print('hello')\n"})
    digest = finish(db, home, job, now, patch, "accepted", "Added greet.py")
    base = f"/jobs/{job}/patches/{digest}"
    assert client.get(base + "/file", params={"path": "greet.py"}).text == "print('hello')\n"
    assert client.get(base + "/file", params={"path": "app.py"}).text == "x = 1\n"
    for bad in ("nope", "../tasks/1/x", "/etc/passwd", ".git/config"):
        assert client.get(base + "/file", params={"path": bad}).status_code == 404
    z = zipfile.ZipFile(io.BytesIO(client.get(base + "/project.zip").content))
    assert sorted(z.namelist()) == ["add-a-greeting-please/app.py", "add-a-greeting-please/greet.py"]
    assert client.get(f"/jobs/{job}/patches/{'0' * 64}/project.zip").status_code == 404

    r = client.post(f"/chats/{cid}/messages", json={"text": "Now in French", "max_sessions": 3, "strategy": "restarted_solo"})
    assert r.status_code == 200, r.text
    second = jobs.get_job(db, UUID(r.json()["job_id"]))
    t = load_task(second["task_path"])
    assert files(home / "chats" / cid / "repo", t.base_commit) == {"app.py", "greet.py"}
    assert "Add a greeting" in t.prompt and "Added greet.py" in t.prompt and t.prompt.rstrip().endswith("Now in French")
    assert second["strategy"] == "restarted_solo" and second["settings"]["max_sessions"] == 3
    shown = client.get(f"/chats/{cid}").json()
    assert [m["text"] for m in shown["messages"]] == ["Add a greeting\nplease", "Now in French"]
    assert client.get(f"/jobs/{second['id']}/detail").json()["goal"] == "Now in French"

    # nothing kept: the next message starts from the same files as this one
    finish(db, home, str(second["id"]), now, None, "no_candidate")
    r = client.post(f"/chats/{cid}/messages", json={"text": "Try again"})
    assert load_task(jobs.get_job(db, UUID(r.json()["job_id"]))["task_path"]).base_commit == t.base_commit
    assert files(project) == {"app.py", ".env"} and (project / "app.py").read_text() == "x = 1\n"


def test_starting_the_same_chat_twice_starts_one_swarm(client, db, src):  # noqa: F811
    body = {"id": str(uuid4()), "text": "Do it"}
    first, again = client.post("/chats", json=body), client.post("/chats", json=body)
    assert first.json() == again.json()
    assert client.post("/chats", json={**body, "text": "Other"}).status_code == 409
    assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 1


def test_refused_messages_leave_nothing(client, db, home, src, tmp_path):  # noqa: F811
    (tmp_path / "file").write_text("x")
    for kw, says in (({"text": "  "}, "write what"), ({"text": "x" * 20_001}, "at most"),
                     ({"folder": "relative/dir"}, "full path"), ({"folder": str(tmp_path / "none")}, "no folder"),
                     ({"folder": str(tmp_path / "file")}, "no folder"), ({"sources": ["nope"]}, "nope"),
                     ({"strategy": "x"}, "strategy"), ({"cap_usd": "0.10"}, "cap")):
        r = new_chat(client, **kw)
        assert r.status_code == 400 and says in r.json()["detail"], (kw, r.text)
    assert client.get("/chats").json() == {"chats": []}
    assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
    left = home / "chats"
    assert not left.exists() or list(left.iterdir()) == []
    assert client.post(f"/chats/{uuid4()}/messages", json={"text": "hi"}).status_code == 404
    assert client.get(f"/chats/{uuid4()}").status_code == 404


def test_task_roots_limit_the_folder_but_not_the_chat(make_client, tmp_path):  # noqa: F811
    allowed, other = tmp_path / "ok", tmp_path / "other"
    allowed.mkdir()
    other.mkdir()
    (allowed / "escape").symlink_to(other)
    c = make_client(task_roots=(allowed,))
    assert c.post("/sources", json={"kind": "api", "agent": "claude", "name": "claude-api"}).status_code == 200
    assert new_chat(c).status_code == 200
    assert new_chat(c, folder=str(allowed)).status_code == 200
    for bad in (other, allowed / "escape"):
        assert new_chat(c, folder=str(bad)).status_code == 400


def test_chats_need_a_sign_in(make_client):  # noqa: F811
    c = make_client(authed=False)
    assert c.get("/chats").status_code == 401 and new_chat(c).status_code == 401


def test_the_users_git_settings_do_not_run(tmp_path, monkeypatch):
    """A hook or fsmonitor in the copied folder must not run while it is only being read."""
    src = tmp_path / "src"
    make_repo(src, {"a": "1"})
    ran = tmp_path / "ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {ran}\n")
    hook.chmod(0o755)
    subprocess.run(["git", "-C", str(src), "config", "core.fsmonitor", str(hook)], check=True, env=GIT_ENV)
    chats.make_repo(tmp_path / "repo", src)
    assert not ran.exists() and files(tmp_path / "repo") == {"a"}


@pytest.mark.parametrize("name, secret", [(".envrc", True), ("secrets.yaml", True), ("service-account-prod.json", True),
                                          ("prod.tfvars", True), ("secrets.py", False), (".env.example", False)])
def test_names_that_look_like_secrets(name, secret):
    assert chats.is_secret(name) is secret
