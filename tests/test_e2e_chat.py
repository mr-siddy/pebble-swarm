"""A chat end to end: swarmd, real Claude Code in its container, the fake provider, the real grader."""
from __future__ import annotations

import time
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from tests.swarmd_stack import e2e_db, fake_stack, job_checks, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture

pytestmark = pytest.mark.docker


def writes(name: str, content: str, says: str) -> list[dict]:
    return [{"tool_calls": [{"name": "Write", "input": {"file_path": f"/work/repo/{name}", "content": content}}],
             "input_tokens": 900, "output_tokens": 100},
            {"text": says, "input_tokens": 600, "output_tokens": 20}]


def test_a_conversation(swarmd, fake_stack, tmp_path):  # noqa: F811
    swarmd.start()
    http = httpx.Client(base_url=swarmd.api, headers=swarmd.headers, timeout=30)
    assert http.post("/sources", json={"kind": "api", "agent": "claude", "name": "claude-api"}).status_code == 200
    ask = {"strategy": "restarted_solo", "max_sessions": 2, "cap_usd": "3"}

    fake_stack.script(turns=writes("hello.py", "print('hi')\n", "I wrote hello.py."))
    cid = str(uuid4())
    r = http.post("/chats", json={"id": cid, "text": "Write a hello program", **ask})
    assert r.status_code == 200, r.text
    job = r.json()["job_id"]
    s = swarmd.wait_closed(job, 240)
    assert (s["outcome"], s["reason"]) == ("accepted", "pass"), swarmd.dump(job)
    job_checks(swarmd.database_url, job, swarmd.home)
    d = http.get(f"/jobs/{job}/detail").json()
    assert d["evidence"][0]["stages"]["visible"]["tested"] is False
    got = http.get(f"/jobs/{job}/patches/{d['frozen_digest']}/file", params={"path": "hello.py"})
    assert got.text.strip() == "print('hi')"

    # the next message starts from hello.py
    test = "import subprocess, sys\n\ndef test_hi():\n    assert subprocess.check_output([sys.executable, 'hello.py']) == b'hi\\n'\n"
    fake_stack.script(turns=writes("test_hello.py", test, "I added a test."))
    job = http.post(f"/chats/{cid}/messages", json={"text": "Add a test", **ask}).json()["job_id"]
    assert swarmd.wait_closed(job, 240)["outcome"] == "accepted", swarmd.dump(job)
    d = http.get(f"/jobs/{job}/detail").json()
    v = d["evidence"][0]["stages"]["visible"]
    assert (v["tested"], v["executed"], v["failures"]) == (True, 1, 0)

    # a question changes nothing and starts one agent only
    fake_stack.script(turns=[{"text": "It prints hi.", "input_tokens": 500, "output_tokens": 15}])
    job = http.post(f"/chats/{cid}/messages", json={"text": "What does it do?", **ask}).json()["job_id"]
    s = swarmd.wait_closed(job, 240)
    assert (s["outcome"], s["reason"]) == ("no_candidate", "answered") and len(s["sessions"]) == 1
    assert http.get(f"/jobs/{job}/detail").json()["attempts"][0]["summary"] == "It prints hi."
    assert len(http.get(f"/chats/{cid}").json()["messages"]) == 3


PACKAGES = """
install = ['''mkdir -p node_modules/greet && echo 'module.exports = who => "hello " + who' > node_modules/greet/index.js''']
checks = ["node check.js"]
start = "node server.js"
url = "http://localhost:8123"
"""


def test_the_agent_and_the_judge_have_the_projects_packages(swarmd, fake_stack, tmp_path):  # noqa: F811
    """Installed by swarm.toml, so that nothing is downloaded: a real installation is in test_environment.py."""
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "swarm.toml").write_text(PACKAGES)
    (folder / "check.js").write_text("if (require('./app.js') !== 'hello you') { console.log('it does not greet'); process.exit(1) }\n")
    (folder / "app.js").write_text("module.exports = require('greet')('you')\n")
    (folder / "server.js").write_text("require('http').createServer((_, r) => r.end(require('./app.js'))).listen(8123, '127.0.0.1')\n")
    swarmd.start()
    http = httpx.Client(base_url=swarmd.api, headers=swarmd.headers, timeout=30)
    assert http.post("/sources", json={"kind": "api", "agent": "claude", "name": "claude-api"}).status_code == 200
    ask = {"strategy": "restarted_solo", "max_sessions": 1, "cap_usd": "3"}

    def told(command: str) -> tuple[dict, dict]:
        fake_stack.script(turns=[{"tool_calls": [{"name": "Bash", "input": {"command": command, "description": "Do it"}}], "input_tokens": 900, "output_tokens": 100},
                                 {"text": "Done.", "input_tokens": 600, "output_tokens": 20}])
        r = http.post("/chats", json={"id": str(uuid4()), "folder": str(folder), "text": "Do it", **ask})
        assert r.status_code == 200, r.text
        job = r.json()["job_id"]
        s = swarmd.wait_closed(job, 240)
        job_checks(swarmd.database_url, job, swarmd.home)
        return s, {e["stage"]: e for e in evidence(swarmd.database_url, job)}

    try:
        # the agent can use them, and cannot write there; what it does there is not in its patch
        s, seen = told("node check.js && ! touch node_modules/greet/x && touch node_modules/.cache/x && git status --porcelain > seen.txt && echo ok >> seen.txt")
        assert (s["outcome"], s["reason"]) == ("accepted", "pass"), s
        final = seen["final"]["metrics"]
        assert [c["path"] for c in final["gate"]["changes"]] == ["seen.txt"]
        assert final["environment"]["ok"] and final["checks"]["list"][0] | {"tail": ""} == {
            "name": "node check.js", "folder": ".", "kind": "test", "ok": True, "timed_out": False, "before": True, "changed_by_patch": False, "tail": ""}
        assert (final["app"]["started"], final["app"]["before"]) == (True, True)
        # what version 0.1 accepted: nothing but the project's own check sees this
        s, seen = told("echo 'module.exports = 1' > app.js")
        assert s["outcome"] == "no_candidate" and seen["screen"]["verdict"] == "rejected:correctness", s
        assert "it does not greet" in seen["screen"]["metrics"]["checks"]["list"][0]["tail"]
    finally:
        swarmd.stop()
        import docker
        with psycopg.connect(swarmd.database_url) as conn:
            for (volume,) in conn.execute("SELECT volume FROM environments WHERE volume IS NOT NULL").fetchall():
                docker.from_env().volumes.get(volume).remove(force=True)


def evidence(database_url: str, job: str) -> list[dict]:
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        return conn.execute("SELECT stage, verdict, metrics FROM evidence WHERE job_id = %s ORDER BY id", (job,)).fetchall()


def test_every_kind_of_agent_works_and_another_one_checks(swarmd, fake_stack, tmp_path):  # noqa: F811
    """Two Claude sources and a Codex one that was connected last. The fake model only knows Claude's tools: what
    writes the file fails in Codex, so as a builder it makes nothing, and as the checker it leaves the result alone."""
    swarmd.start()
    http = httpx.Client(base_url=swarmd.api, headers=swarmd.headers, timeout=30)
    for agent, name in (("claude", "one"), ("claude", "two"), ("codex", "last")):
        r = http.post("/sources", json={"kind": "api", "agent": agent, "name": name})
        assert r.status_code == 200, r.text
    fake_stack.script(turns=[
        {"tool_calls": [{"name": "Bash", "input": {"command": "sleep 3; echo 'x = 1' > made.py", "description": "Write it"}},
                        {"name": "exec_command", "input": {"cmd": "sleep 3"}}],
         "input_tokens": 900, "output_tokens": 100}, {"text": "It is there.", "input_tokens": 600, "output_tokens": 20}])
    r = http.post("/chats", json={"id": str(uuid4()), "text": "Make made.py", "strategy": "adaptive_swarm", "cap_usd": "10"})
    job = r.json()["job_id"]
    seen, until = [], time.monotonic() + 240
    while time.monotonic() < until and (d := http.get(f"/jobs/{job}/detail").json())["state"] != "closed":
        seen += [x["vitals"] for x in d["attempts"] if x["kind"] == "explore" and x["state"] == "running"]
        time.sleep(0.3)
    assert swarmd.wait_closed(job, 5)["outcome"] == "accepted", swarmd.dump(job)
    job_checks(swarmd.database_url, job, swarmd.home)
    d = http.get(f"/jobs/{job}/detail").json()
    a, b, check = [x for x in d["attempts"] if x["kind"] == "explore"]
    assert [x["source"] for x in (a, b, check)] == ["one", "last", "last"]
    assert all(x["state"] == "succeeded" for x in (a, b, check))              # nobody was stopped
    assert a["patch_digest"] and check["parent_digest"] == a["patch_digest"] == d["frozen_digest"] == check["patch_digest"]
    # how they did, live and at the end
    assert any(v.get("context") and v.get("box", "").startswith("swarm-agent-") and v.get("memory_used") for v in seen), seen[-3:]
    v, w = a["vitals"], b["vitals"]
    assert (v["input"], v["output"], v["calls"]) == (1500, 120, 2) and v["context"] == 620 and v["memory"] > 0
    with psycopg.connect(swarmd.database_url, row_factory=dict_row) as conn:
        kept = conn.execute("SELECT result FROM attempts WHERE id = ANY(%s::uuid[]) ORDER BY created_at", ([a["id"], b["id"]],)).fetchall()
    assert [(x["result"]["cli"], len(x["result"]["prompt_sha256"])) for x in kept] == [(v["program"], 64), (w["program"], 64)]
    assert v["program"][0].isdigit() and w["program"][0].isdigit() and w["input"] and 0 < w["compact_at"] < w["window"]
    assert any(x["vitals"].get("compact_at", 0) > 100_000 for x in d["attempts"] if x["source"] == "one")
    # who told whom what
    who = {a["id"]: "a", b["id"]: "b", check["id"]: "check", None: "swarm", "you": "you"}
    said = [(m["kind"], who[m["from"]], who[m["to"]]) for m in d["messages"]]
    assert said[:3] == [("ask", "you", "swarm"), ("task", "swarm", "a"), ("task", "swarm", "b")] and said[-1] == ("result", "swarm", "you")
    assert ("done", "a", "swarm") in said and ("check", "swarm", "a") in said
    task = next(m for m in d["messages"] if m["to"] == check["id"] and m["kind"] == "task")
    assert task["of"][0] == a["id"] and task["text"].startswith("check this result and finish it, with Flint's changes")
