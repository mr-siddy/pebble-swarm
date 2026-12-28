"""Running a project on the user's computer. The programs are real, small and end with the test."""
from __future__ import annotations

import asyncio
import os
import socket
import sys
import time

import pytest

from swarm.tui import running
from swarm.tui.running import Program, Suggestion, asked_to_run, suggested

SERVER = ("import http.server,sys,time; time.sleep(float(sys.argv[2])); "
          "http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), http.server.SimpleHTTPRequestHandler).serve_forever()")


@pytest.fixture
def port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(port: int, after: float = 0) -> str:
    return f'"{sys.executable}" -c "{SERVER}" {port} {after}'


async def until(true, seconds: float = 15) -> None:
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it did not happen in time"
        await asyncio.sleep(0.05)


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True


@pytest.mark.parametrize("answer, want", [
    ("Do this:\n```run\npython3 -m app 8000\nhttp://localhost:8000\n```", Suggestion("python3 -m app 8000", "http://localhost:8000")),
    ("```run\n$ npm test\n```\nBye.", Suggestion("npm test")),
    ("```run\na\n```\nor\n```run\nb\nhttp://0.0.0.0:5000/x\n```", Suggestion("b", "http://localhost:5000/x")),
    ("```run\na\nb\n```", None), ("```run\na\nhttp://example.com\n```", None), ("```run\na\nhttp://localhost.evil.com\n```", None),
    ("```run\na\nhttp://localhost:80@evil.com/\n```", None), ("```run\na\nhttp://localhost:99999\n```", None),
    ("```sh\nrm -rf /\n```", None), ("```run\n\n```", None), ("```run\npython3 -m app", None), ("```run\n" + "x" * 1_001 + "\n```", None), ("", None)])
def test_only_a_clear_suggestion_counts(answer, want):
    assert suggested(answer) == want


@pytest.mark.parametrize("text, want", [
    ("start local server", True), ("Please run the app again.", True), ("restart the dev server", True), ("open it", True),
    ("start building the react based webapp", False), ("run the app and fix what breaks", False), ("add a start button", False),
    ("start the server on another port when it is taken", False), ("start over", False)])
def test_a_message_that_only_asks_to_start_it(text, want):
    assert asked_to_run(text) is want


def test_it_runs_only_when_its_address_answers_and_stops_with_all_it_started(tmp_path, port):
    (tmp_path / "index.html").write_text("hello")

    async def go():
        # a shell that stays, with the server as its child
        p = Program(Suggestion(f"{serve(port, 1)} & echo child $!; wait", f"http://localhost:{port}"), tmp_path)
        await p.start()
        await until(lambda: p.lines)
        assert p.going and p.url == ""              # started, but not said to run
        await until(lambda: p.url)
        assert (p.url, p.status) == (f"http://localhost:{port}", 200)
        child = int(p.lines[0].split()[1])
        await p.stop()
        assert not p.going and p.stopped and not await running.taken(p.url)
        await until(lambda: gone(child))
    asyncio.run(go())


def test_an_address_it_prints_is_found(tmp_path, port):
    async def go():
        p = Program(Suggestion(f"printf '\\033[32mLocal: http://127.0.0.1:{port}/\\033[0m\\n'; exec {serve(port)}"), tmp_path)
        await p.start()
        await until(lambda: p.url)
        assert p.url == f"http://127.0.0.1:{port}/" and p.lines[0] == f"Local: http://127.0.0.1:{port}/"
        await p.stop()
    asyncio.run(go())


def test_one_that_fails_says_so(tmp_path):
    async def go():
        p = Program(Suggestion("pwd; echo no such thing >&2; exit 3", "http://localhost:1"), tmp_path)
        await p.start()
        await until(lambda: not p.going)
        assert p.code == 3 and p.url == "" and not p.stopped
        assert list(p.lines) == [str(tmp_path.resolve()), "no such thing"]
    asyncio.run(go())


def test_what_the_shell_left_behind_still_counts(tmp_path, port):
    async def go():
        p = Program(Suggestion(f"{serve(port)} >/dev/null 2>&1 &", f"http://127.0.0.1:{port}"), tmp_path)
        await p.start()
        await until(lambda: p.url)
        assert p.going
        await p.stop()
        assert not p.going and not await running.taken(f"http://127.0.0.1:{port}")
    asyncio.run(go())


def test_one_that_will_not_end_is_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(running, "STOP_S", 0.5)

    async def go():
        p = Program(Suggestion("trap '' TERM; echo ready; while true; do sleep 0.1; done"), tmp_path)
        await p.start()
        await until(lambda: p.lines)
        await p.stop()
        assert not p.going
    asyncio.run(go())


def test_its_output_is_bounded(tmp_path):
    async def go():
        p = Program(Suggestion("i=0; while [ $i -lt 500 ]; do echo $i; i=$((i+1)); done; head -c 300000 /dev/zero | tr '\\0' x"), tmp_path)
        await p.start()
        await until(lambda: not p.going)
        assert len(p.lines) == running.LINES and all(len(x) <= running.LINE_CHARS + 1 for x in p.lines)
    asyncio.run(go())
