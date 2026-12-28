"""An agent's steps, read from its CLI's output while it runs. The two streams were recorded from the pinned
CLIs in the agent image, talking to swarm.fakeprovider."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from swarm import activity
from swarm.activity import MAX_LINE, MAX_STEPS, Reader

FIXTURES = Path(__file__).parent / "fixtures" / "agents"


def read(agent: str, raw: bytes, chunk: int | None = None) -> list[tuple]:
    """The steps as they end up: a later report of a step replaces the earlier one."""
    r, steps = Reader(agent, repo="/tmp/r"), {}
    for i in range(0, len(raw), chunk or len(raw) or 1):
        for s in r.feed(raw[i:i + (chunk or len(raw))]):
            steps[s.key] = s
    return [(s.kind, s.text, s.detail, s.ok) for s in steps.values()]


CLAUDE = [
    ("say", "Let me look at the code.", "", True), ("read", "a.py", "", True), ("edit", "a.py", "+2 −1", True),
    ("edit", "b.py", "+1", True), ("test", "python -m pytest -q", "no tests ran in 0.00s", False),
    ("say", "Fixed: rounding happens once.", "", True)]
CODEX = [
    ("say", "Let me look at the code.", "", True), ("run", "cat a.py", "", True), ("edit", "a.py", "", True),
    ("test", "python -m pytest -q", "no tests ran in 0.00s", False), ("say", "Fixed.", "", True)]


@pytest.mark.parametrize("agent, want", [("claude", CLAUDE), ("codex", CODEX)])
@pytest.mark.parametrize("chunk", [None, 7])
def test_real_streams(agent, want, chunk):
    assert read(agent, (FIXTURES / f"{agent}_stream.jsonl").read_bytes(), chunk) == want


@pytest.mark.parametrize("agent, marker", [("claude", b'"tool_result"'), ("codex", b'"item.completed","item":{"id":"item_5"')])
def test_a_step_is_open_until_its_result_arrives(agent, marker):
    lines = (FIXTURES / f"{agent}_stream.jsonl").read_bytes().splitlines(True)
    test = max(i for i, x in enumerate(lines) if marker in x)
    assert read(agent, b"".join(lines[:test]))[-1] == ("test", "python -m pytest -q", "", None)


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("raw", [
    b"", b"\xff\xfe\n[1]\nnull\n{}\n", b'{"type":"assistant"}\n{"type":"assistant","message":{"content":[1,{"type":"tool_use"}]}}\n',
    b'{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"unknown"}]},"tool_use_result":7}\n',
    b'{"type":"item.completed","item":{"id":[],"type":"command_execution","command":4}}\n{"type":"item.completed","item":3}\n',
    b'{"type":"item.started","item":{"id":"a","type":"file_change","changes":[5,{"path":2}]}}\n', b"[" * 100_000 + b"\n",
])
def test_junk_is_dropped(agent, raw):
    assert read(agent, raw) == []


@pytest.mark.parametrize("command", ["sleep 60", "pytest -q"])
def test_what_claude_code_writes_itself_is_not_output(command):
    def ran(text, error):
        call = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": command}}]}}
        back = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": text, "is_error": error}]}}
        return Reader("claude").feed(b"".join(json.dumps(x).encode() + b"\n" for x in (call, back)))[-1]
    quiet = ran("(Bash completed with no output)", False)
    assert (quiet.ok, quiet.output) == (True, "")
    cut = ran("The user doesn't want to proceed with this tool use. The tool use was rejected. STOP what you are doing.", True)
    assert (cut.ok, cut.detail, cut.output) == (False, "interrupted", "")


def said(text: str) -> bytes:
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}).encode() + b"\n"


def test_an_agent_cannot_fill_the_memory_or_the_database():
    r = Reader("claude")
    assert r.feed(b"x" * (3 * MAX_LINE)) == [] and len(r._rest) <= MAX_LINE
    assert [s.text for s in r.feed(b"still the long line\n" + said("next"))] == ["next"]
    assert len(r.feed(said("y" * 5_000))[0].text) <= activity.MAX_TEXT + 1
    assert sum(len(r.feed(said("a"))) for _ in range(MAX_STEPS + 50)) == MAX_STEPS - 2


def test_logins_and_keys_are_blacked_out():
    secret = "sk-ant-oat01-" + "Ab3_" * 10
    jwt = "eyJhbGciOiJSUzI1NiJ9." + "a1B2" * 10 + "." + "c3D4" * 10
    (s,) = Reader("claude").feed(said(f"The login is {secret} and {jwt}."))
    assert s.text == "The login is [hidden] and [hidden]."


def test_text_cannot_carry_control_characters():
    (s,) = Reader("claude").feed(said("a\x00b\x1b[31mred\n\nnext"))
    assert s.text == "ab[31mred next"


def test_steps_are_stored_once_with_their_times(db, now, seed_job, seed_attempt):
    attempt = seed_attempt(seed_job())
    r = Reader("codex", repo="/tmp/r")
    lines = (FIXTURES / "codex_stream.jsonl").read_bytes().splitlines(True)
    activity.store(db, attempt, r.feed(b"".join(lines[:6])), now)
    activity.store(db, attempt, r.feed(b"".join(lines[6:])), now + timedelta(seconds=5))
    steps = activity.of_attempts(db, [attempt])[attempt]
    assert [(s["kind"], s["ok"]) for s in steps] == [(k, ok) for k, _, _, ok in CODEX]
    cat = steps[1]
    assert (cat["started_at"], cat["ended_at"]) == (now.isoformat(), (now + timedelta(seconds=5)).isoformat())
    assert activity.of_attempts(db, []) == {}
    assert len(activity.of_attempts(db, [attempt], limit=2)[attempt]) == 2


def test_a_command_is_shown_without_the_files_it_writes():
    def shown(command):
        line = {"type": "item.started", "item": {"id": "1", "type": "command_execution", "command": command}}
        (step,) = Reader("codex").feed(json.dumps(line).encode() + b"\n")
        return step.kind, step.text
    write = "cd /work/repo && cat > app.py <<'E'\nimport pytest  # pytest\nE\ncat > b.py <<E\nx\nE\npython app.py"
    assert shown(write) == ("run", "cat > app.py; cat > b.py; python app.py")
    assert shown("cd /work/repo\npytest -q") == ("test", "pytest -q")
    assert shown("cat > app.py <<'E'\nnever closed") == ("run", "cat > app.py")
    assert shown("cd /work/repo") == ("run", "cd /work/repo") and shown("ls -a") == ("run", "ls -a")
    assert shown("cd /work/repository && ls") == ("run", "cd /work/repository && ls")


@pytest.mark.parametrize("output, exit_ok, want", [
    ("1 failed, 11 passed in 0.21s\n", True, (False, "1 failed, 11 passed in 0.21s")),     # `pytest | tail` ends well all the same
    ("==== 13 passed in 0.72s ====\n?? tests/__pycache__/\n", True, (True, "13 passed in 0.72s")),
    ("Tests  24 passed (24)\nDuration 1s\n", True, (True, "Tests 24 passed (24)")), ("Ran 3 tests in 0.1s\n\nOK\n", True, (True, "OK")),
    ("test result: ok. 5 passed; 0 failed; 0 ignored\n", True, (True, "test result: ok. 5 passed; 0 failed; 0 ignored")),
    ("FAIL\texample.com/x\t0.1s\n", False, (False, "FAIL example.com/x 0.1s")), ("/usr/local/bin/npm\n", True, (True, "")),
    (None, False, (False, ""))])
def test_a_test_run_says_what_the_tests_said(output, exit_ok, want):
    assert activity._tested(output, exit_ok) == want
