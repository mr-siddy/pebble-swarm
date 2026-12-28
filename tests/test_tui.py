"""The terminal app, driven by key presses, against a made-up swarmd."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from swarm import cli, service
from swarm.install import InstallError
from swarm.tui import feed, graph, logo, patches
from swarm.tui.app import COMMANDS, SwarmApp
from swarm.tui.client import Client
from swarm.tui.views import Agents, DiffScreen, Graph, Panel

PATCH = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-x = 1\n+x = 2\n+y = 3\n"
T0 = "2026-12-27T10:00:00+00:00"


def step(kind, text, ok=True, detail="") -> dict:
    return {"id": 1, "kind": kind, "text": text, "detail": detail, "ok": ok, "started_at": T0, "ended_at": None}


def agent(name="Flint", state="running", steps=(), **over) -> dict:
    return {"id": name, "kind": "explore", "role": "work", "name": name, "state": state, "source": "spare",
            "started_at": T0, "ended_at": None if state == "running" else "2026-12-27T10:01:05+00:00",
            "steps": list(steps), "patch_digest": None, "summary": "", "error": None} | over


def job(state="open", attempts=(), **over) -> dict:
    return {"state": state, "outcome": None, "reason": None, "created_at": T0, "now": "2026-12-27T10:00:42+00:00",
            "sources": [{"name": "spare", "agent": "claude", "blocked": False}], "attempts": list(attempts),
            "frozen_digest": None, "evidence": [], "charged_micros": 0, "shadow_micros": 0, "cancel_requested": False} | over


def world(*swarms, total=None) -> dict:
    return {"now": "2026-12-27T10:00:42+00:00", "total": total or len(swarms), "swarms": list(swarms)}


def in_world(jid, d, name="fix-rounding", chat=None) -> dict:
    """A job of these tests as GET /world tells it."""
    return {"job_id": jid, "name": name, "state": d["state"], "outcome": d["outcome"], "reason": d["reason"], "created_at": T0,
            "closed_at": T0 if d["state"] == "closed" else None, "cancel_requested": False, "chat_id": chat,
            "agents": [{"id": a["id"], "name": a["name"], "source": a["source"], "state": a["state"], "patch": bool(a["patch_digest"]),
                        "verdict": None, "built_on": None} for a in d["attempts"]]}


DONE = job("closed", [agent(state="succeeded", steps=[step("edit", "a.py"), step("test", "pytest", True, "4 passed")],
                            patch_digest="d1", summary="I set x to **2**.")],
           outcome="accepted", reason="pass", frozen_digest="d1", shadow_micros=120_000,
           evidence=[{"digest": "d1", "stage": "screen", "verdict": "pass", "stages": {"visible": {"tested": True}}}])


def words(view, width=100) -> str:
    c = Console(width=width, record=True, file=open("/dev/null", "w"))
    c.print(view)
    return c.export_text()


# ---------------------------------------------------------------- lines of text


def test_a_working_agent_shows_its_newest_steps_and_its_login():
    d = job(attempts=[agent(steps=[step("read", f"f{i}.py") for i in range(6)] + [step("test", "pytest -q", None)])])
    short, full = words(feed.swarm(d)), words(feed.swarm(d, everything=True))
    assert "Flint  Claude Code · spare · 42s" in short and "Testing with pytest -q" in short
    assert "3 earlier steps" in short and "f0.py" not in short
    assert "f0.py" in full and "earlier" not in full


@pytest.mark.parametrize("d, want", [
    (DONE, ["I set x to 2.", "Done, tests pass", "1 agent · 1m 05s · about $0.12 of plan use, not charged", "a.py  +2 −1", "/apply"]),
    (DONE | {"evidence": []}, ["Done, but there were no tests to run"]),
    (DONE | {"outcome": "inconclusive"}, ["Done, but some tests fail"]),
    (DONE | {"outcome": "no_candidate", "reason": "answered", "charged_micros": 1}, ["Answered, no files changed", "$0.01 charged"]),
    (DONE | {"outcome": "cancelled"}, ["Stopped"]),
    (DONE | {"outcome": "no_candidate", "reason": "deadline_passed"}, ["No usable result came of it (deadline passed)"]),
    (job(), ["Getting the swarm ready"]), (job(attempts=[agent(state="succeeded")]), ["Checking the result"]),
    (job(sources=[{"name": "spare", "agent": "claude", "blocked": True}]), ["Waiting for spare"]),
])
def test_what_a_swarm_says(d, want):
    out = words(feed.swarm(d, files=[("a.py", 2, 1)]))
    assert all(w in out for w in want), out


def test_an_agent_cannot_send_codes_to_the_terminal():
    evil = "a\x1b]0;owned\x07\x1b[2Jb\r"
    out = words(feed.swarm(DONE | {"attempts": [agent(state="succeeded", summary=evil, error=evil, steps=[step("say", evil)], name=evil)]},
                           everything=True, files=[(evil, 1, 1)]))
    assert not any(c in out for c in "\x1b\x07\r")


def test_the_logo_is_the_same_every_time_and_ends_in_grains():
    assert logo.pixels() == logo.pixels() and len(logo.render().plain.splitlines()) == logo.HEIGHT // 2
    row = logo.pixels()[9]
    assert all(row[:10]) and None in row[12:20] and any(row[18:])


# ---------------------------------------------------------------- patches


def test_patches_apply_in_order_or_not_at_all(tmp_path):
    second = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n x = 2\n-y = 3\n+y = 4\n"
    inside = tmp_path / "sub"           # in a larger repository
    inside.mkdir()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    file = inside / "a.py"
    file.write_text("x = 1\n")
    patches.apply(inside, [PATCH, second])
    assert file.read_text() == "x = 2\ny = 4\n"
    file.write_text("x = 1\n")
    with pytest.raises(patches.ApplyError):
        patches.apply(inside, [PATCH, PATCH])
    assert file.read_text() == "x = 1\n"
    assert patches.changes(PATCH) == [("a.py", 2, 1)] and patches.changes(b"") == []


def test_binary_files_are_applied_too(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                              check=True, capture_output=True).stdout
    file, made = tmp_path / "b.bin", []
    git("init", "-q")
    for i in range(3):
        file.write_bytes(bytes((7 * x * (i + 1)) % 256 for x in range(300)))
        git("add", "-A")
        made.append(git("diff", "--cached", "--binary"))
        git("commit", "-qm", "x")
    want = file.read_bytes()
    git("checkout", "-q", "HEAD~2")
    patches.apply(tmp_path, made[1:])
    assert file.read_bytes() == want


@pytest.mark.parametrize("path", ["../out.py", ".git/hooks/post-checkout", "link/out.py"])
def test_a_patch_stays_in_the_folder(tmp_path, path):
    folder = tmp_path / "p"
    folder.mkdir()
    (folder / "link").symlink_to(tmp_path)
    new = f"diff --git a/{path} b/{path}\nnew file mode 100755\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n".encode()
    with pytest.raises(patches.ApplyError):
        patches.apply(folder, [new])
    assert not (tmp_path / "out.py").exists() and not (folder / ".git").exists()


# ---------------------------------------------------------------- the app


class Swarmd:
    """Answers like swarmd, and remembers what it was asked."""

    def __init__(self) -> None:
        self.sources = [self.source("claude"), self.source("spare")]
        self.asked: list[tuple[str, str, dict | None]] = []
        self.jobs: dict[str, dict] = {}
        self.next, self.down, self.world = DONE, False, world()

    @staticmethod
    def source(name: str) -> dict:
        return {"name": name, "kind": "subscription", "agent": "claude", "model": "m", "max_parallel": 2,
                "blocked_until": None, "key_loaded": True}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        body, path = json.loads(r.content) if r.content else None, r.url.path
        self.asked.append((r.method, path, body))
        if path == "/world":
            return httpx.Response(200, json=self.world)
        if path == "/sources":
            return httpx.Response(200, json={"sources": self.sources})
        if path.endswith("/check"):
            return httpx.Response(200, json={"logged_in": path != "/sources/spare/check"})
        if r.method == "POST" and path.startswith("/chats"):
            jid = f"j{len(self.jobs)}"
            self.jobs[jid] = self.next
            return httpx.Response(200, json={"id": "c", "job_id": jid})
        if path == "/chats":
            return httpx.Response(200, json={"chats": [{"id": "abcdef0123", "title": "Old one", "folder": self.folder}]})
        if path.startswith("/chats/"):
            self.jobs["old"] = DONE
            return httpx.Response(200, json={"messages": [{"text": "Set x", "job_id": "old"}]})
        if path.endswith("/detail"):
            return httpx.Response(200, json=self.jobs[path.split("/")[2]])
        if "/patches/" in path:
            return httpx.Response(200, content=PATCH)
        if path.endswith("/cancel"):
            self.jobs[path.split("/")[2]] = DONE | {"outcome": "cancelled"}
        return httpx.Response(200, json={"ok": True, "code": "abc", "jobs": []})

    def sent(self) -> list[tuple[str, dict]]:
        return [(p, b) for m, p, b in self.asked if m == "POST" and p.startswith("/chats")]


@pytest.fixture
def swarmd(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_API_URL", "http://swarmd")
    monkeypatch.setenv("SWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("swarm.tui.app.POLL_S", 0.05)
    s = Swarmd()
    s.folder = str(tmp_path.resolve())
    return s


def drive(swarmd, folder: Path, script, **kwargs) -> SwarmApp:
    app = SwarmApp(folder / "home", folder, Client(httpx.MockTransport(swarmd)), own_service=kwargs.pop("own_service", False))

    async def go() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause(0.2)

            async def type_(text: str, wait: float = 0.3) -> None:
                app.prompt.fill(text)
                await pilot.press("enter")
                await pilot.pause(wait)
            await script(app, pilot, type_)
    asyncio.run(go())
    return app


def screen(app: SwarmApp) -> str:
    return "\n".join("".join(seg.text for seg in line) for line in app.screen._compositor.render_strips())


def test_it_opens_with_the_name_the_logins_and_the_folder(swarmd, tmp_path):
    async def script(app, pilot, type_):
        out = screen(app)
        assert "Pebble Swarm v" in out and "2 logins · claude, spare" in out and "Your files change only when" in out
        assert "adaptive swarm (shift+tab to cycle)" in out and "What should the swarm do?" in out
        await pilot.press("shift+tab")
        assert "independent branches" in screen(app)
    drive(swarmd, tmp_path, script)


def test_a_message_starts_a_swarm_and_apply_changes_the_folder(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        out = screen(app)
        assert "❯ Set x to 2" in out and "Done, tests pass" in out and "a.py  +2 −1" in out
        assert (tmp_path / "a.py").read_text() == "x = 1\n"
        await type_("/diff")
        assert isinstance(app.screen, DiffScreen) and "+y = 3" in screen(app)
        await pilot.press("escape")
        await type_("/apply")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and "Applied to your folder" in screen(app)
        await type_("/apply")
        assert "nothing new to apply" in screen(app)
        await type_("/use spare")
        await type_("Now y")
    app = drive(swarmd, tmp_path, script)
    (p1, b1), (p2, b2) = swarmd.sent()
    assert p1 == "/chats" and b1 == {"id": app.chat, "text": "Set x to 2", "folder": str(tmp_path), "strategy": "adaptive_swarm", "sources": None}
    assert p2 == f"/chats/{app.chat}/messages" and b2 == {"text": "Now y", "strategy": "adaptive_swarm", "sources": ["spare"]}


def test_a_message_waits_for_the_swarm_and_esc_stops_it(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = job(attempts=[agent(steps=[step("run", "ls", None)])])
        await type_("One")
        assert "Running ls" in screen(app) and "esc to stop" in screen(app)
        await type_("Two")
        assert len(swarmd.sent()) == 1 and "1 waiting" in screen(app)
        swarmd.next = DONE
        swarmd.jobs["j0"] = DONE
        await pilot.pause(0.3)
        assert len(swarmd.sent()) == 2
        swarmd.next = job(attempts=[agent()])
        await type_("Three")
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert ("POST", "/jobs/j2/cancel", None) in swarmd.asked and app.working() is None
    drive(swarmd, tmp_path, script)


def test_the_menu_completes_and_runs_commands(swarmd, tmp_path):
    async def script(app, pilot, type_):
        menu = app.query_one("#menu")
        await pilot.press("/")
        assert menu.display and menu.option_count == len(COMMANDS)
        await pilot.press("m", "tab")
        assert app.prompt.text == "/mode " and not menu.display
        await pilot.press("enter")
        await pilot.pause(0.1)
        await pilot.press("down", "enter")
        await pilot.pause(0.1)
        assert app.mode == 1 and not menu.display
        await type_("/logins")
        assert "not signed in: /login claude spare" in screen(app)
        await type_("/nonsense")
        assert "There is no command /nonsense" in screen(app)
        await type_("/help")
        await pilot.press("up")
        assert app.prompt.text == "/help"
        await pilot.press("ctrl+j", "x")
        assert app.prompt.text == "/help\nx"
    drive(swarmd, tmp_path, script)
    assert all(hasattr(SwarmApp, f"do_{c}") for c in COMMANDS) and swarmd.sent() == []


def test_resume_brings_back_a_conversation_and_new_forgets_it(swarmd, tmp_path):
    async def script(app, pilot, type_):
        await type_("/resume")
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert "❯ Set x" in screen(app) and "Done, tests pass" in screen(app)
        await type_("Go on")
        assert swarmd.sent()[0][0] == "/chats/abcdef0123/messages"
        await type_("/new")
        assert app.turns == [] and "Set x" not in screen(app)
    drive(swarmd, tmp_path, script)


def test_login_uses_the_clis_own_sign_in(swarmd, tmp_path, monkeypatch):
    seen = []

    async def sign_in(self, agent, name):
        seen.append((agent, name))
        swarmd.sources.append(Swarmd.source(name))
    monkeypatch.setattr(SwarmApp, "sign_in", sign_in)

    async def script(app, pilot, type_):
        await type_("/login")
        await pilot.press("enter")
        await pilot.pause(0.2)
        await type_("/login claude work")
        assert "Signed in to Claude Code as work" in screen(app).replace("\n", " ")
    drive(swarmd, tmp_path, script)
    assert seen == [("claude", "claude-2"), ("claude", "work")]


def test_without_a_login_nothing_is_sent(swarmd, tmp_path):
    swarmd.sources = []

    async def script(app, pilot, type_):
        assert "Connect your first agent: type /login" in screen(app)
        await type_("Hello")
        assert "Type /login first" in screen(app)
    drive(swarmd, tmp_path, script)
    assert swarmd.sent() == []


def test_the_home_folder_is_never_copied(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    async def script(app, pilot, type_):
        assert "Starts with an empty project" in screen(app)
        await type_("Write a program")
        await type_("/apply")
        assert "has no folder" in screen(app)
    drive(swarmd, tmp_path, script)
    assert swarmd.sent()[0][1]["folder"] is None


def test_it_starts_the_service_and_replaces_an_old_one(swarmd, tmp_path, monkeypatch):
    did = []
    monkeypatch.setattr(service, "outdated", lambda h: "stop" not in did)
    monkeypatch.setattr(service, "stop", lambda h: did.append("stop"))
    monkeypatch.setattr(service, "start", lambda h, p, say: (did.append("start"), say("Starting the database")))

    async def script(app, pilot, type_):
        assert "Pebble Swarm is running" in screen(app)
    drive(swarmd, tmp_path, script, own_service=True)
    assert did == ["stop", "start"]


def test_a_command_while_it_starts_is_told_to_wait(swarmd, tmp_path, monkeypatch):
    go, starts = threading.Event(), []
    swarmd.down = True
    monkeypatch.setattr(service, "outdated", lambda h: False)
    monkeypatch.setattr(service, "start", lambda h, p, say: starts.append(1) or go.wait(5))

    async def script(app, pilot, type_):
        await type_("/logins")
        assert "still starting" in screen(app)
        await type_("Set x")
        swarmd.down = False
        go.set()
        await pilot.pause(0.4)
        assert len(swarmd.sent()) == 1 and starts == [1]
    drive(swarmd, tmp_path, script, own_service=True)


def test_the_first_start_ever_can_be_watched_from_every_view(swarmd, tmp_path, monkeypatch):
    go, installed = threading.Event(), []

    def headers():
        if not installed:
            raise InstallError("not set up yet")
        return {}
    monkeypatch.setattr(cli, "_auth_headers", headers)
    monkeypatch.setattr(service, "outdated", lambda h: False)
    monkeypatch.setattr(service, "start", lambda h, p, say: go.wait(5) and installed.append(1))

    async def script(app, pilot, type_):
        for _ in range(2):
            await pilot.press("tab")
            await pilot.pause(0.2)
            assert "still starting" in screen(app)
        go.set()
        await pilot.pause(1.3)
        assert installed and "No swarm yet" in screen(app)
    drive(swarmd, tmp_path, script, own_service=True)


def test_a_service_that_does_not_start_is_explained_and_tried_again(swarmd, tmp_path, monkeypatch):
    def fail(*a):
        raise service.ServiceError("Docker is not running")
    swarmd.down = True
    monkeypatch.setattr(service, "outdated", lambda h: False)
    monkeypatch.setattr(service, "start", fail)

    async def script(app, pilot, type_):
        assert "Docker is not running" in screen(app)
        swarmd.down = False
        await type_("Go")
        assert len(swarmd.sent()) == 1
    drive(swarmd, tmp_path, script, own_service=True)


def test_ctrl_c_clears_then_leaves(swarmd, tmp_path):
    async def script(app, pilot, type_):
        app.prompt.fill("half a thought")
        await pilot.press("ctrl+c")
        assert app.prompt.text == "" and app.is_running
        await pilot.press("ctrl+c")
        assert "ctrl+c again" in screen(app)
        await pilot.press("ctrl+c")
        assert app._exit
    drive(swarmd, tmp_path, script)


# ---------------------------------------------------------------- the agent view


def team(running=True) -> dict:
    first = agent("Flint", "succeeded", [step("say", "I look first") | {"id": 1}, step("edit", "a.py", detail="+2 −1") | {"id": 2}],
                  patch_digest="d1", summary="Rounded **once**.")
    second = agent("Opal", "running" if running else "lost", [step("test", "pytest -q", None) | {"id": 3}], source="claude", parent_digest="d1")
    return job(attempts=[first, second], name="fix-rounding", goal="The total is one cent off",
               evidence=[{"digest": "d1", "stage": "screen", "verdict": "pass", "stages": {}}])


def two_swarms(swarmd) -> None:
    old = DONE | {"name": "old-one", "goal": "Set x", "attempts": [DONE["attempts"][0] | {"id": "Flint-of-old"}]}
    swarmd.jobs = {"old": old, "new": team()}
    swarmd.world = world(in_world("old", old, "old-one"), in_world("new", team()))


def test_the_agent_view_goes_from_swarm_to_agent_to_its_work(swarmd, tmp_path):
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        app.prompt.fill("half a thought")
        await pilot.press("tab")
        await pilot.pause(0.3)
        out = screen(app)
        assert isinstance(app.screen, Agents) and "2 swarms · 1 agent working" in out
        assert all(x in out for x in ("Fix rounding", "Old one", "Flint", "Opal", "its changes passed", "The total is one cent off"))
        assert app.job == "new" and "Testing with pytest -q" in out          # the working agent is chosen
        await pilot.press("enter", "up")
        await pilot.pause(0.1)
        assert "Edited a.py  +2 −1" in screen(app)
        await pilot.press("right", "up", "enter")
        await pilot.pause(0.4)
        out = screen(app)
        assert isinstance(app.screen, Panel) and app.screen.query_one(".chosen") and "I look first" in out
        assert "Answer" in out and "Rounded once." in out and "a.py  +2 −1" in out
        await pilot.press("d")
        assert isinstance(app.screen, DiffScreen) and "+y = 3" in screen(app)
        await pilot.press("escape", "right")
        await pilot.pause(0.3)
        assert "built on Flint's changes" in screen(app)
        await pilot.press("d")
        await pilot.pause(0.1)
        assert isinstance(app.screen, Panel) and "no changes to show" in screen(app)
        await pilot.press("escape", "left", "left", "down")
        await pilot.pause(0.3)
        assert app.job == "old" and "Set x" in screen(app)
        await pilot.press("escape")
        assert len(app.screen_stack) == 1 and app.prompt.text == "half a thought"
    drive(swarmd, tmp_path, script)


def test_the_agent_view_follows_new_work_and_keeps_what_was_chosen(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.tui.views.LOOK_S", 0.05)
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        await type_("/agents")
        d = team()
        d["attempts"][1]["steps"] += [step("run", "ls", None) | {"id": 4}]
        swarmd.jobs["new"] = d
        swarmd.world = world(*swarmd.world["swarms"], in_world("newer", job(), "newer-one"))
        await pilot.pause(0.3)
        view = app.screen
        assert view.column("steps").chosen == "4" and "Running ls" in screen(app)      # at the end, so it goes along
        assert app.job == "new" and view.column("swarms").chosen == "new" and "Newer one" in screen(app)
        await pilot.press("right", "right", "up")
        d["attempts"][1]["steps"] += [step("run", "pwd", None) | {"id": 5}]
        await pilot.pause(0.3)
        assert view.column("steps").chosen == "3" and "Running pwd" in screen(app)
        view.column("steps").action_cursor_down()
        view.draw()                     # a redraw right after the key, before any message about it
        assert view.column("steps").chosen == "4"
        swarmd.down = True
        await pilot.pause(0.2)
        assert "Reconnecting" in screen(app) and "Running pwd" in screen(app)
    drive(swarmd, tmp_path, script)


@pytest.mark.parametrize("view", [Agents, Graph])
def test_an_answer_that_comes_after_its_view_was_left_is_dropped(swarmd, tmp_path, monkeypatch, view):
    two_swarms(swarmd)
    late = []

    async def look(self) -> None:
        late.append(self)
        self.app.show("chat")
        await self.query("*").remove()          # the moment between leaving and being gone
    monkeypatch.setattr(view, "look", look)

    async def script(app, pilot, type_):
        app.show("agents" if view is Agents else "graph")
        await pilot.pause(0.3)
        assert late and app.is_running and len(app.screen_stack) == 1
    drive(swarmd, tmp_path, script)


def test_a_view_behind_another_one_rests(swarmd, tmp_path, monkeypatch):
    two_swarms(swarmd)
    turns, wait_for = [], asyncio.wait_for

    async def counted(waiting, timeout):
        turns.append(1)
        if len(turns) > 200:            # it would never let go of the app
            await asyncio.sleep(0.01)
        return await wait_for(waiting, timeout)

    async def script(app, pilot, type_):
        await pilot.press("tab")
        await pilot.pause(0.2)
        behind = app.screen
        app.push_screen(DiffScreen(PATCH))
        await pilot.pause(0.1)
        monkeypatch.setattr("swarm.tui.views.asyncio.wait_for", counted)
        behind.wake.set()
        await pilot.pause(0.3)
        assert len(turns) < 5
    drive(swarmd, tmp_path, script)


def test_a_finished_swarm_is_asked_for_once(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.tui.views.LOOK_S", 0.05)
    swarmd.jobs, swarmd.world = {"old": DONE}, world(in_world("old", DONE))

    async def script(app, pilot, type_):
        await pilot.press("tab")
        await pilot.pause(0.4)
    drive(swarmd, tmp_path, script)
    assert [p for _, p, _ in swarmd.asked].count("/jobs/old/detail") == 1


@pytest.mark.parametrize("command", ["/agents", "/graph"])
def test_the_views_without_a_swarm_say_what_to_do(swarmd, tmp_path, command):
    async def script(app, pilot, type_):
        await type_(command)
        assert "No swarm yet" in screen(app)
        await pilot.press("enter", "up", "g", "a", "right")
        await pilot.press("ctrl+c")
        assert app.is_running and len(app.screen_stack) == 1
    drive(swarmd, tmp_path, script)


def test_tab_goes_through_the_views_and_back(swarmd, tmp_path):
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        for want in (Agents, Graph):
            await pilot.press("tab")
            assert isinstance(app.screen, want)
        await pilot.press("shift+tab")
        assert isinstance(app.screen, Agents) and app.mode == 0
        await pilot.press("shift+tab")
        assert len(app.screen_stack) == 1
        await pilot.press("tab")
        await pilot.pause(0.1)
        await pilot.click("Bar", offset=(18, 0))
        assert isinstance(app.screen, Graph)
        await pilot.click("Bar", offset=(3, 0))
        assert len(app.screen_stack) == 1
    drive(swarmd, tmp_path, script)


def test_an_agent_cannot_send_codes_to_the_views(swarmd, tmp_path):
    evil = "a\x1b]0;owned\x07\x1b[2Jb\r[bold]"
    a = agent(evil, "succeeded", [step("say", evil) | {"id": 1}, step("edit", evil, detail=evil) | {"id": 2}], id="x", summary=evil, error=evil, source=evil)
    d = DONE | {"attempts": [a], "name": evil, "goal": evil}
    swarmd.jobs, swarmd.world = {"j": d}, world(in_world("j", d, evil))

    async def script(app, pilot, type_):
        for keys in (["tab"], ["right", "enter"], ["escape", "g"], ["down", "up", "left", "right"], ["escape"]):
            await pilot.press(*keys)
            await pilot.pause(0.3)
            assert not any(c in screen(app) for c in "\x1b\x07\r"), keys
    drive(swarmd, tmp_path, script)


# ---------------------------------------------------------------- the graph


def settled(nodes, links, w=120, h=34) -> tuple[graph.Layout, graph.Picture]:
    layout, picture = graph.Layout(), graph.Picture()
    layout.wide, picture.w, picture.h = w / 2 / h, w, h
    layout.show(nodes, links)
    layout.settle(400)
    picture.look(layout, None)
    return layout, picture


def many(n) -> dict:
    d = job("closed", [agent(x, "succeeded") for x in ("Flint", "Opal", "Jasper")], outcome="accepted")
    out = [in_world(f"j{i}", d, f"swarm-{i}", chat="c" if i < 3 else None) for i in range(n)]
    for i, s in enumerate(out):
        s["agents"] = [a | {"id": f"{i}{a['id']}"} for a in s["agents"]]
        s["agents"][1]["built_on"] = s["agents"][0]["id"]
    return world(*out)


def test_the_graph_settles_without_overlap_and_the_same_way_every_time():
    layout, picture = settled(*graph.of_world(many(20)))
    again, _ = settled(*graph.of_world(many(20)))
    assert layout.places() == again.places()
    at, nodes = layout.places(), list(layout.nodes.values())
    for i, a in enumerate(nodes):
        for b in nodes[:i]:
            assert ((at[a.id][0] - at[b.id][0]) ** 2 + (at[a.id][1] - at[b.id][1]) ** 2) ** 0.5 > a.r + b.r, (a.id, b.id)
    rows = picture.draw(layout, "j3")
    text = "\n".join("".join(s.text for s in r) for r in rows)
    assert len(rows) == 34 and all(sum(len(s.text) for s in r) == 120 for r in rows)
    assert all(f"Swarm {i}" in text for i in range(20))


def test_new_nodes_join_and_the_others_stay_where_they_are():
    layout, _ = settled(*graph.of_world(many(5)))
    before = layout.places()
    layout.show(*graph.of_world(many(6)))
    after = layout.places()
    assert all(after[i] == at for i, at in before.items()) and "j5" in after
    assert layout.nodes["j5"].grown == 0 and layout.step() > 0


def test_only_the_newest_swarms_are_drawn_and_an_agent_has_a_dot_for_each_file():
    nodes, links = graph.of_world(many(graph.SHOWN + 5))
    assert sum(n.kind == "swarm" for n in nodes) == graph.SHOWN and nodes[0].id == "j5"
    assert not [k for k in links if k.kind == "talk"]
    a = agent(steps=[step("edit", f"f{i % 60}.py") for i in range(120)] + [step("say", "hm"), step("test", "pytest", False)])
    nodes, links = graph.of_swarm("j", job(attempts=[a], name="x"))
    dots = [n for n in nodes if n.kind == "step"]
    assert len(dots) == graph.DOTS and dots[-1].hollow and all(n.parent == "Flint" for n in dots)
    assert [k.kind for k in graph.of_swarm("j", team())[1]].count("built") == 1


def test_the_graph_view_goes_into_a_swarm_and_an_agent(swarmd, tmp_path):
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        await type_("/graph", 0.6)
        out = screen(app)
        assert "2 swarms · 1 working" in out and "Old one" in out and "Fix rounding" in out and "Flint" in out
        assert app.screen.chosen == "new"
        await pilot.press("enter")
        await pilot.pause(0.6)
        view = app.screen
        assert view.inside == "new" and "The total is one cent off" in screen(app) and "Opal" in screen(app)
        view.choose("Flint/edit/a.py")
        assert "Edited a.py  +2 −1" in str(view.query_one("#about").render())
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert isinstance(app.screen, Panel) and app.screen.step == "2" and app.screen.agent == "Flint"
        await pilot.press("escape")
        assert app.screen is view
        await pilot.press("escape")
        assert isinstance(app.screen, Graph) and app.screen.inside is None
        at = app.screen.picture.on_screen(*app.screen.layout_.places()["old"])
        await pilot.click("#canvas", offset=(int(at[0]), int(at[1] / 2)))
        assert app.screen.chosen == "old"
        await pilot.press("a")
        await pilot.pause(0.2)
        assert isinstance(app.screen, Agents) and app.job == "old"
    drive(swarmd, tmp_path, script)


def test_the_arrows_choose_the_node_in_that_direction():
    layout = graph.Layout()
    layout.show([graph.Node(i, "swarm", 1, "#ffffff") for i in "abc"], [])
    for i, (x, y) in {"a": (0, 0), "b": (10, 2), "c": (2, 10)}.items():
        layout.nodes[i].x, layout.nodes[i].y = x, y
    assert [layout.towards("a", *d) for d in ((1, 0), (0, 1), (-1, 0))] == ["b", "c", "a"]


def test_the_commands_do_not_load_the_screen():
    code = "import sys, swarm.app_cli; print('textual' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "False"
