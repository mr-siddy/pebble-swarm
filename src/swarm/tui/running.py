"""Running a project on the user's own computer: the only code here that starts something outside a container.

An agent may suggest a command in its answer; the user is shown all of it and decides, each time. It then runs in
their folder with their rights, in a process group of its own, so that stopping it also ends what it started.
"Running" is said only after its address has answered.
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from rich.text import Text

from swarm.tui import feed
from swarm.tui.theme import AMBER, DOT, GREEN, MUTED, RED, SPINNER

LINES, LINE_CHARS = 200, 400        # of its output that are kept
SHOWN = 6                           # lines, unless everything is shown
LOOK_S = 0.5                        # how often its address is asked
STOP_S = 5.0                        # to end by itself, before it is killed
MOST = 1_000                        # characters of a suggested command

_BLOCK = re.compile(r"^```run[ \t]*\n(.*?)\n[ \t]*```[ \t]*$", re.M | re.S)
_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\])(?::\d{1,5})?(?:/[^\s\"'<>)\]]*)?(?![\w.@:-])")
_CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)")
# "start the local server", "please run the app again": nothing to build
_ASKED = re.compile(r"(?:(?:please|now|can you|could you|ok|okay)[ ,]+)*(?:re-?)?(?:start|run|launch|serve|open)(?: up)?"
                    r"(?: (?:the|this|my|a|it|local|dev|development|web|project'?s?))*"
                    r"(?: (?:server|app|webapp|website|site|page|project|game|frontend|backend|it))"
                    r"(?: (?:up|again|now|please|locally|here|for me|on (?:my computer|localhost)))*[.!?]*", re.I)


@dataclass(frozen=True)
class Suggestion:
    command: str
    url: str = ""                   # where it should answer; "": not known


def address(url: str) -> str:
    """`url` as a browser here can open it, if it is on this computer; else ""."""
    if not _URL.fullmatch(url):
        return ""
    try:
        if urlsplit(url).port == 0:
            return ""
    except ValueError:              # a port that cannot be
        return ""
    return re.sub(r"//(?:0\.0\.0\.0|\[::\])", "//localhost", url)


def suggested(answer: str) -> Suggestion | None:
    """The last ```run block of an agent's answer: one line with the command, then perhaps one with its address.
    `answer` has no control or invisible characters any more (feed.clean), so what is shown is what would run."""
    found = _BLOCK.findall(answer)
    lines = [x.strip() for x in found[-1].splitlines() if x.strip()] if found else []
    if not lines or len(lines) > 2 or len(lines[0]) > MOST:
        return None
    url = address(lines[1]) if len(lines) == 2 else ""
    if len(lines) == 2 and not url:
        return None                 # two commands, or an address somewhere else
    command = lines[0].removeprefix("$ ").strip()
    return Suggestion(command, url) if command and not command.startswith("#") else None


def asked_to_run(text: str) -> bool:
    """Whether a message only asks to start the project."""
    return len(text) <= 100 and _ASKED.fullmatch(" ".join(text.split())) is not None


async def taken(url: str) -> bool:
    """Whether some program has the address already: its answer would be taken for the new one's."""
    parts = urlsplit(url)
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)), 2)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


class Program:
    """One command that runs, or ran, in the user's folder."""

    def __init__(self, what: Suggestion, folder: Path) -> None:
        self.what, self.folder = what, folder
        self.lines: deque[str] = deque(maxlen=LINES)
        self.url, self.status = "", 0       # the address that answered, and how
        self.code: int | None = None        # its exit status, when it has ended
        self.stopped = False                # by the user
        self.started, self.ended = time.monotonic(), 0.0
        self._process: asyncio.subprocess.Process | None = None
        self._printed: list[str] = []       # addresses it named itself
        self._tasks: list[asyncio.Task] = []

    @property
    def going(self) -> bool:
        return self._process is not None and not self.ended

    @property
    def seconds(self) -> float:
        return (self.ended or time.monotonic()) - self.started

    async def start(self) -> None:
        """OSError if it cannot be started."""
        # without a terminal many programs keep their output to themselves, or colour it anyway
        env = os.environ | {"PYTHONUNBUFFERED": "1", "NO_COLOR": "1"}
        self._process = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", self.what.command, cwd=self.folder, env=env, start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self.started = time.monotonic()
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._watch())]

    async def _read(self) -> None:
        rest = b""
        while chunk := await self._process.stdout.read(65_536):
            *lines, rest = re.split(rb"[\r\n]+", rest + chunk)
            for line in lines:
                self._line(line)
            rest = rest[-65_536:]           # a line without end
        self._line(rest)

    def _line(self, raw: bytes) -> None:
        text = _CODES.sub("", raw[:16_384].decode("utf-8", "replace"))
        text = "".join(c for c in text.expandtabs(4) if c.isprintable()).rstrip()
        if not text:
            return
        self.lines.append(text if len(text) <= LINE_CHARS else text[:LINE_CHARS] + "…")
        for found in _URL.findall(text):
            if (url := address(found.rstrip(".,;"))) and url not in self._printed and len(self._printed) < 5:
                self._printed.append(url)

    async def _watch(self) -> None:
        """Until it ends, look for its address. The shell can end before what it started."""
        async with httpx.AsyncClient(timeout=2.0, trust_env=False, verify=False) as client:     # only this computer
            while self._process.returncode is None or self._alive():
                for url in [] if self.url else dict.fromkeys(x for x in (self.what.url, *self._printed) if x):
                    try:
                        async with client.stream("GET", url) as r:
                            status = r.status_code
                    except (httpx.HTTPError, httpx.InvalidURL):
                        continue
                    if self._process.returncode is None or self._alive():      # not another program's answer
                        self.url, self.status = url, status
                    break
                await asyncio.sleep(LOOK_S)
        await asyncio.wait(self._tasks[:1], timeout=1)          # its last words
        self.code, self.ended = self._process.returncode, time.monotonic()

    def _alive(self) -> bool:
        return self._signal(0)

    def _signal(self, number: int) -> bool:
        """To it and all it started; False if nothing of them is left."""
        try:
            os.killpg(self._process.pid, number)
            return True
        except (ProcessLookupError, PermissionError):           # a Mac says the latter of ones that have ended
            return False

    async def stop(self) -> None:
        if not self.going:
            return
        self.stopped = True
        self._signal(signal.SIGTERM)
        await asyncio.wait(self._tasks[1:], timeout=STOP_S)
        if self.going:
            self._signal(signal.SIGKILL)
            await asyncio.wait(self._tasks[1:], timeout=STOP_S)

    def kill(self) -> None:
        """At once, when there is no time or event loop left."""
        if self.going:
            self.stopped = True
            self._signal(signal.SIGKILL)


def shown(p: Program, tick: int, everything: bool) -> Text:
    """How it is doing, and the last lines it printed."""
    took = f"  {feed.took(p.seconds)}"
    if p.going and p.url:
        out = Text.assemble((DOT, GREEN), f" Running at {p.url}")
        if p.status >= 400:
            out.append(f", which answers with status {p.status}", AMBER)
        out.append(" · /stop ends it", MUTED)
    elif p.going:
        where = f" · {p.what.url} does not answer yet" if p.what.url else " · no address seen"
        out = Text.assemble((SPINNER[tick % len(SPINNER)], AMBER), " Stopping" if p.stopped else " Started", (took + where + " · /stop ends it", MUTED))
    elif p.stopped:
        out = Text.assemble((DOT, MUTED), " Stopped", (took, MUTED))
    elif p.code == 0:
        out = Text.assemble((DOT, GREEN), " Ended", (took, MUTED))
    else:
        out = Text.assemble((DOT, RED), f" Ended with status {p.code}", (took, MUTED))
    lines = list(p.lines) if everything else list(p.lines)[-SHOWN:]
    for line in lines:
        out.append(f"\n  {line}", MUTED)
    return out
