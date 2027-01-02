"""The terminal app, driven by key presses, against a made-up swarmd."""
from __future__ import annotations

import asyncio
import json
import random
import re
import socket
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from rich.console import Console, Group
from textual.widgets import Static

from swarm import cli, service
from swarm.install import InstallError
from swarm.tui import feed, graph, logo, patches, replay, terminal, views
from swarm.tui.app import COMMANDS, SwarmApp
from swarm.tui.client import Client
from swarm.tui.prompt import Prompt
from swarm.tui.theme import GREEN, agent_colour
from swarm.tui.views import Agents, DiffScreen, Graph, Panel, Talk

PATCH = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-x = 1\n+x = 2\n+y = 3\n"
T0 = "2026-12-27T10:00:00+00:00"


def step(kind, text, ok=True, detail="") -> dict:
    return {"id": 1, "kind": kind, "text": text, "detail": detail, "ok": ok, "started_at": T0, "ended_at": None}


def agent(name="Flint", state="running", steps=(), **over) -> dict:
    return {"id": name, "agent_id": None, "kind": "explore", "role": "work", "name": name, "state": state, "source": "spare",
            "started_at": T0, "ended_at": None if state == "running" else "2026-12-27T10:01:05+00:00",
            "steps": list(steps), "patch_digest": None, "summary": "", "error": None} | over


def job(state="open", attempts=(), **over) -> dict:
    return {"state": state, "outcome": None, "reason": None, "created_at": T0, "now": "2026-12-27T10:00:42+00:00",
            "sources": [{"name": "spare", "agent": "claude", "blocked": False}], "attempts": list(attempts),
            "frozen_digest": None, "evidence": [], "charged_micros": 0, "shadow_micros": 0, "cancel_requested": False} | over


def world(*swarms, total=None) -> dict:
    return {"now": "2026-12-27T10:00:42+00:00", "total": total or len(swarms), "swarms": list(swarms)}


def in_world(jid, d, name="fix-rounding", folder=None, **over) -> dict:
    """A swarm with one round, as GET /world tells it. One with a folder has the id s-<name of the folder>."""
    now = {"job_id": jid, "state": d["state"], "outcome": d["outcome"], "reason": d["reason"], "created_at": T0,
           "closed_at": T0 if d["state"] == "closed" else None, "cancel_requested": False}
    return now | {"id": f"s-{name}" if folder else jid, "chat_id": f"s-{name}" if folder else None, "name": name, "folder": folder,
                  "rounds": [now | {"text": d.get("goal") or "Set x", "agents": [a["id"] for a in d["attempts"]]}],
                  "agents": [{"id": a["agent_id"] or a["id"], "name": a["name"], "role": a["role"], "source": a["source"], "state": a["state"],
                              "patch": bool(a["patch_digest"]), "verdict": None, "built_on": None, "attempt_id": a["id"], "job_id": jid, "turns": 1,
                              "retired": False, "started_at": a["started_at"], "ended_at": a["ended_at"]} for a in d["attempts"]]} | over


def person(d, a, jid="new", **over) -> dict:
    """An agent of a round as GET /agents/{id} tells it."""
    turn = {k: a.get(k) for k in ("id", "state", "role", "source", "started_at", "ended_at", "summary", "error", "patch_digest", "steps", "lost_reason")}
    return {"id": a["agent_id"] or a["id"], "chat_id": "c", "project": "chess", "folder": "/chess", "name": a["name"], "source": a["source"],
            "kind": "orchestrator" if a["role"] == "route" else "worker", "remembers": True, "can_talk": True, "working": a["state"] == "running",
            "now": d["now"], "messages": [],
            "turns": [turn | {"job_id": jid, "from": "orchestrator", "task": "Round the total once", "verdict": "pass" if a["patch_digest"] else None,
                              "ended_by": None, "vitals": a.get("vitals") or {}}]} | over


def wants(n, text, state="proven", why="", proof="test", expect="") -> dict:
    return {"n": n, "words": text, "proof": proof, "expect": expect, "state": state, "why": why}


def card(tag, *asked, **over) -> dict:
    """What GET /jobs/{id}/detail says of the result. Without requirements: of a round of before there were any."""
    return {"tag": tag, "changed": {"files": 1, "paths": ["a.py"]}, "requirements": list(asked), "assumed": [], "risks": [],
            "checks": [{"name": "tests", "ok": True, "text": "4 pass"}], "shots": [], "left_out": 0} | over


DONE = job("closed", [agent(state="succeeded", steps=[step("edit", "a.py"), step("test", "pytest", True, "4 passed")],
                            patch_digest="d1", summary="I set x to **2**.")],
           outcome="accepted", reason="pass", frozen_digest="d1", shadow_micros=120_000, card=card("unproven"),
           evidence=[{"digest": "d1", "stage": "screen", "verdict": "pass", "stages": {"visible": {"tested": True}}}])
HELD = DONE | {"outcome": "inconclusive", "reason": "deadline_passed", "card": card("ungraded")}           # it waits for /apply


def words(view, width=100) -> str:
    c = Console(width=width, record=True, file=open("/dev/null", "w"))
    c.print(view)
    return c.export_text()


# ---------------------------------------------------------------- lines of text


def test_a_working_agent_shows_its_newest_steps_and_its_login():
    d = job(attempts=[agent(steps=[step("read", f"f{i}.py") for i in range(6)] + [step("test", "pytest -q", None)])])
    short, full = words(feed.swarm(d)), words(feed.swarm(d, everything=True))
    assert "Flint  Claude Code · spare · 42s" in short and "Testing with pytest -q" in short
    assert "3 earlier steps (" in short and "f0.py" not in short
    assert "f0.py" in full and "earlier" not in full
    assert "1 earlier step (" in words(feed.swarm(job(attempts=[agent(steps=d["attempts"][0]["steps"][-5:])])))


WROTE = DONE | {"outcome": "no_candidate", "reason": "answered", "card": None, "frozen_digest": None, "documents": {"digest": "d1", "paths": ["docs/superpowers/specs/shop.md"]}}


@pytest.mark.parametrize("d, want", [
    (DONE, ["I set x to 2.", "Done, tests pass", "1 agent · 1m 05s · about $0.12 of plan use, not charged", "a.py +2 −1", "/apply"]),
    ({k: v for k, v in DONE.items() if k != "card"}, ["Done, tests pass", "a.py +2 −1"]),        # from a service that is older than this app
    (DONE | {"evidence": []}, ["Done, but there were no tests to run"]),
    (DONE | {"outcome": "inconclusive"}, ["Done, but some tests fail"]),
    (HELD, ["Not checked to the end (deadline passed)", "/apply puts"]),
    (DONE | {"outcome": "inconclusive", "reason": "deadline_passed", "card": None}, ["It did not finish (deadline passed)"]),
    (DONE | {"outcome": "no_candidate", "reason": "answered", "charged_micros": 1, "card": None}, ["Answered, no files changed", "$0.01 charged"]),
    (WROTE, ["Wrote docs/superpowers/specs/shop.md", "Not in your folder yet", "/apply puts it there"]),
    (WROTE | {"reason": "deadline_passed"}, ["No usable result came of it. Wrote docs/superpowers/specs/shop.md"]),
    (DONE | {"outcome": "cancelled", "card": None}, ["Stopped"]),
    (HELD | {"outcome": "cancelled", "reason": "cancelled"}, ["Stopped", "/apply puts"]),
    (DONE | {"outcome": "no_candidate", "reason": "deadline_passed", "card": None}, ["No usable result came of it (deadline passed)"]),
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
    """Answers like swarmd, and remembers what it was asked. A folder has one swarm; one message of it is worked on at a time."""

    def __init__(self) -> None:
        self.sources = [self.source("claude"), self.source("spare")]
        self.asked: list[tuple[str, str, dict | None]] = []
        self.jobs: dict[str, dict] = {}
        self.chats: dict[str, dict] = {}
        self.people: dict[str, dict] = {}       # answers of GET /agents/{id}; else they are made from the newest job
        self.next, self.down, self.world, self.ahead = DONE, False, world(), False
        self.documents, self.patches = {"folder": "", "documents": []}, {}
        self.wishes: dict[str, str] = {}        # by chat, and "all"

    @staticmethod
    def source(name: str) -> dict:
        return {"name": name, "kind": "subscription", "agent": "claude", "model": "m", "max_parallel": 2,
                "blocked_until": None, "key_loaded": True}

    kinds = [{"id": cli, "cli": cli, "how": "subscription", "logins": logins, "default": models[0], "efforts": ["low", "high"], "at_once": None,
              "blocked": False, "models": [{"id": m, "about": "", "refused": m == "gpt-9"} for m in models]}
             for cli, logins, models in (("claude", ["claude", "spare"], ["claude-sonnet-5-5", "claude-opus-5-6"]), ("codex", ["codex-2"], ["gpt-8", "gpt-9"]))]

    @staticmethod
    def picked(b: dict) -> dict | None:
        on, _, model = (b["model"] or "").rpartition("/")
        return {"on": on or "claude", "model": model, **({"effort": b["effort"]} if b.get("effort") else {})} if model else None

    def chat(self, cid: str, folder: str | None, *said: tuple[str, dict], title="Old one") -> dict:
        """A swarm that is there already, with what was said to it and what came of that."""
        c = self.chats[cid] = {"id": cid, "title": title, "name": title, "folder": folder, "fresh_from": 0, "agents": [], "messages": [], "picks": {}}
        for text, d in said:
            self.start(c, self.say(c, text), d)
        return c

    def say(self, c: dict, text: str, mid: str | None = None, to: str | None = None, state="waiting") -> dict:
        n = len(c["messages"]) + 1
        name = next((a["name"] for a in c["agents"] if a["id"] == to), None)
        c["messages"].append({"id": mid or f"m{n}", "position": n, "text": text, "at": f"2026-12-27T10:{n:02d}:00+00:00", "state": state, "job_id": None,
                              "attempt_id": None, "to": to, "to_name": name, "told_at": None, "facts": {}})
        return c["messages"][-1]

    def start(self, c: dict, m: dict, d: dict | None = None) -> None:
        jid = f"j{len(self.jobs)}"
        self.jobs[jid] = d or self.next
        m |= {"state": "started", "job_id": jid, "facts": {"ahead": self.ahead}}

    def working(self, c: dict) -> bool:
        return any(m["job_id"] and self.jobs[m["job_id"]]["state"] != "closed" for m in c["messages"])

    def message(self, path: str, b: dict) -> httpx.Response:
        c = next((c for c in self.chats.values() if path == f"/chats/{c['id']}/messages" or path == "/chats" and b["folder"] and c["folder"] == b["folder"]), None)
        c = c or self.chat(b["id"], b["folder"], title=b["text"])
        m = next((m for m in c["messages"] if m["id"] == b["message_id"]), None)
        if m is None:
            hears = next((a for a in c["agents"] if a["id"] == b["to"] and a["working"]), None)
            m = self.say(c, b["text"], b["message_id"], b["to"], "telling" if hears else "waiting")
            if not self.working(c):
                self.start(c, m)
        return httpx.Response(200, json={"id": c["id"], "message_id": m["id"], "state": m["state"], "job_id": m["job_id"], "left_out": [], "too_large": 0})

    def about(self, who: str) -> httpx.Response:
        if who in self.people:
            return httpx.Response(200, json=self.people[who])
        jid, d, a = next((j, d, a) for j, d in reversed(self.jobs.items()) for a in d["attempts"] if who in (a["id"], a["agent_id"]))
        return httpx.Response(200, json=person(d, a, jid))

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        body, path = json.loads(r.content) if r.content else None, r.url.path
        self.asked.append((r.method, path, body))
        if path == "/world":
            return httpx.Response(200, json=self.world)
        if path == "/models":
            return httpx.Response(200, json={"kinds": self.kinds} if r.method == "GET" else {"pick": self.picked(body)})
        if path.endswith("/documents"):
            return httpx.Response(200, json=self.documents)
        if path.endswith("/preferences"):
            of = path.split("/")[2] if path.startswith("/chats/") else "all"
            if r.method == "POST":
                if len(body["text"]) > 12_000:
                    return httpx.Response(400, json={"detail": "preferences can have at most 12,000 characters, not 12,001"})
                self.wishes[of] = body["text"]
                return httpx.Response(200, json=body)
            return httpx.Response(200, json={"text": self.wishes.get(of, "")} | ({} if of == "all" else {"all": self.wishes.get("all", "")}))
        if path.endswith("/model"):
            c = self.chats[path.split("/")[2]]
            if body["model"] == "nope":
                return httpx.Response(400, json={"detail": "there is no model 'nope' for your logins"})
            if body["who"] in ("orchestrator", "claude", "codex"):
                c["picks"] = {k: v for k, v in c["picks"].items() if k != body["who"]} | ({body["who"]: p} if (p := self.picked(body)) else {})
            return httpx.Response(200, json={"pick": self.picked(body)})
        if path == "/sources":
            return httpx.Response(200, json={"sources": self.sources})
        if path.endswith("/check"):
            return httpx.Response(200, json={"logged_in": path != "/sources/spare/check"})
        if path.startswith("/agents/"):
            return self.about(path.split("/")[2])
        if r.method == "POST" and (path == "/chats" or path.endswith("/messages")):
            return self.message(path, body)
        if path == "/chats":
            return httpx.Response(200, json={"chats": [{k: c[k] for k in ("id", "title", "folder")} for c in reversed(self.chats.values())]})
        if path.startswith("/chats/"):
            c = self.chats[path.split("/")[2]]
            if r.method == "DELETE":
                next(m for m in c["messages"] if m["id"] == path.split("/")[4])["state"] = "dropped"
            elif path.endswith("/fresh"):
                if self.working(c):
                    return httpx.Response(409, json={"detail": "The swarm is still working. Stop it first."})
                c["fresh_from"] = len(c["messages"])
            elif r.method == "GET":
                waiting = next((m for m in c["messages"] if m["state"] == "waiting"), None)
                if waiting and not self.working(c):
                    self.start(c, waiting)
                return httpx.Response(200, json=c)
            return httpx.Response(200, json={"ok": True, "looked": True})
        if path.endswith("/detail"):
            return httpx.Response(200, json=self.jobs[path.split("/")[2]])
        if "/shots/" in path:
            return httpx.Response(200, content=b"\x89PNG")
        if "/patches/" in path:
            if (one := self.patches.get(path.rsplit("/", 1)[-1])) is not None:
                return httpx.Response(200, content=one)
            return httpx.Response(200, content=PATCH)
        if path.endswith("/cancel"):
            self.jobs[path.split("/")[2]] = DONE | {"outcome": "cancelled", "card": None}
        return httpx.Response(200, json={"ok": True, "code": "abc", "jobs": []})

    def sent(self) -> list[tuple[str, dict]]:
        return [(p, b) for m, p, b in self.asked if m == "POST" and (p == "/chats" or p.startswith("/chats/") and p.endswith("/messages"))]

    def did(self, method: str, end: str) -> int:
        return sum(m == method and p.endswith(end) for m, p, _ in self.asked)


@pytest.fixture
def swarmd(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_API_URL", "http://swarmd")
    monkeypatch.setenv("SWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("swarm.tui.app.POLL_S", 0.05)
    s = Swarmd()
    s.folder = str(tmp_path.resolve())
    return s


def drive(swarmd, folder: Path, script, **kwargs) -> SwarmApp:
    return app_drive(swarmd, folder, script, **kwargs)


def app_drive(swarmd, folder: Path, script, **kwargs) -> SwarmApp:
    app = SwarmApp(folder / "home", folder, Client(httpx.MockTransport(swarmd)), own_service=kwargs.pop("own_service", False))

    size = kwargs.pop("size", (110, 40))

    async def go() -> None:
        async with app.run_test(size=size) as pilot:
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
        assert "Pebble Swarm v" in out and "2 logins · claude, spare" in out and "Results go into this folder unless they fail" in out
        assert "the orchestrator decides (shift+tab to cycle)" in out and "What should the swarm do?" in out
        await pilot.press("shift+tab")
        assert "adaptive swarm" in screen(app)
    drive(swarmd, tmp_path, script)


def test_a_result_goes_into_the_folder_and_can_be_taken_back(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        out = screen(app)
        assert "❯ Set x to 2" in out and "Done, tests pass" in out and "a.py +2 −1" in out
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and "In your folder · /diff shows the changes · /undo takes it out" in out
        await type_("/diff")
        assert isinstance(app.screen, DiffScreen) and "+y = 3" in screen(app)
        await pilot.press("escape")
        await type_("/apply")
        assert "nothing new to apply" in screen(app)
        await type_("/undo")
        assert (tmp_path / "a.py").read_text() == "x = 1\n" and "Not in your folder yet" in screen(app)
        await type_("/apply")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and app.kept.applied() == ["j0"]
        await type_("/use spare")
        await type_("Now y")
    app = drive(swarmd, tmp_path, script)
    (p1, b1), (p2, b2) = swarmd.sent()
    assert b1.pop("message_id") != b2.pop("message_id")
    assert p1 == "/chats" and b1 == {"id": app.chat, "text": "Set x to 2", "folder": str(tmp_path), "strategy": "orchestrated", "sources": None, "to": None}
    assert p2 == f"/chats/{app.chat}/messages" and b2 == {"text": "Now y", "strategy": "orchestrated", "sources": ["spare"], "to": None}
    assert swarmd.did("POST", "/folder") >= 3               # after each change of the folder the swarm looks at it again
    assert [b for m, p, b in swarmd.asked if p.endswith("/folder")] == [{"applied": ["j0"], "undone": []}, {"applied": [], "undone": ["j0"]}, {"applied": ["j0"], "undone": []},
                                                                      {"applied": ["j1"], "undone": []}][:swarmd.did("POST", "/folder")]


def test_swarmd_hears_later_what_it_missed(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        assert app.kept.untold() == {}
        swarmd.down = True
        await type_("/undo")
        assert (tmp_path / "a.py").read_text() == "x = 1\n" and app.kept.untold() == {"j0": False} and "as it was before that result" in screen(app)
        swarmd.down = False
        app.kept.mark(["of-another-chat"], True)
        await type_("Now y")
        assert app.kept.untold() == {"of-another-chat": True}
    drive(swarmd, tmp_path, script)
    asked = [(p.rsplit("/", 1)[1], b) for m, p, b in swarmd.asked if m == "POST"]
    said = next(i for i, (_, b) in enumerate(asked) if b.get("text") == "Now y")
    assert asked[said - 1] == ("folder", {"applied": [], "undone": ["j0"]})


def test_results_wait_if_the_user_wants_to_be_asked(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def script(app, pilot, type_):
        await type_("/apply ask")
        assert "only when you type /apply" in screen(app)
        await type_("Set x to 2")
        assert "Not in your folder yet" in screen(app) and (tmp_path / "a.py").read_text() == "x = 1\n"
        await type_("/apply")
        assert "In your folder" in screen(app) and (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n"
    drive(swarmd, tmp_path, script)

    async def again(app, pilot, type_):
        assert app.kept.ask                                     # remembered
    drive(swarmd, tmp_path, again)


@pytest.mark.parametrize("change, said", [
    ("mine", "Not in your folder: patch"), ("held", "because it was not checked to the end"),
    ("failed", "because it failed"), ("link", "it creates links")])
def test_a_result_that_needs_a_look_is_not_put_in_the_folder(swarmd, tmp_path, monkeypatch, change, said):
    text = "mine = 0\n" if change == "mine" else "x = 1\n"
    (tmp_path / "a.py").write_text(text)
    if change in ("held", "failed"):
        swarmd.next = HELD if change == "held" else DONE | {"outcome": "rejected", "reason": "rejected:proof", "card": card("failed", wants(1, "x is 2", "failed"))}
    if change == "link":
        monkeypatch.setitem(globals(), "PATCH", b"diff --git a/l b/l\nnew file mode 120000\n--- /dev/null\n+++ b/l\n@@ -0,0 +1 @@\n+/etc\n\\ No newline at end of file\n")

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        assert said in screen(app), screen(app)
        assert (tmp_path / "a.py").read_text() == text and not (tmp_path / "l").is_symlink()
    drive(swarmd, tmp_path, script)


def test_undo_never_loses_what_the_user_wrote_since(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        (tmp_path / "a.py").write_text("x = 5\n")
        await type_("/undo")
        assert "Nothing was changed" in screen(app) and (tmp_path / "a.py").read_text() == "x = 5\n"
    drive(swarmd, tmp_path, script)


def test_opening_the_folder_again_goes_on_with_its_swarm(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    c = swarmd.chat("abcdef0123", swarmd.folder, ("Set x", DONE))
    c["agents"] = [{"id": "o", "name": "Orchestrator", "kind": "orchestrator", "source": "spare", "working": False},
                   {"id": "f", "name": "Flint", "kind": "worker", "source": "spare", "working": False}]

    async def script(app, pilot, type_):
        out = screen(app)
        assert "❯ Set x" in out and "Done, tests pass" in out and "the swarm of this folder, with Flint" in out
        assert "Not in your folder yet" in out                  # not by itself: the user was away
        await type_("/apply")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n"
        await type_("Go on")
        assert [p for p, _ in swarmd.sent()] == ["/chats/abcdef0123/messages"] and len(swarmd.chats) == 1
    drive(swarmd, tmp_path, script)

    async def again(app, pilot, type_):
        assert "In your folder" in screen(app) and "❯ Go on" in screen(app)
        await type_("/resume")
        assert "A folder has one swarm" in screen(app)
    drive(swarmd, tmp_path, again)


def test_a_long_conversation_opens_at_its_end(swarmd, tmp_path):
    swarmd.chat("c", swarmd.folder, *((f"Message {i}.", says_how("ls") | {"evidence": []}) for i in range(1, 8)))

    async def script(app, pilot, type_):
        assert [t.text for t in app.turns] == [f"Message {i}." for i in (4, 5, 6, 7)] and \
            any("3 earlier messages" in str(v.render()) for v in app.query("#feed > Static"))
    drive(swarmd, tmp_path, script)


def test_a_swarm_that_works_is_followed_when_its_folder_is_opened(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    c = swarmd.chat("c", swarmd.folder, ("Set x", job(attempts=[agent(steps=[step("run", "ls", None)])])))
    swarmd.say(c, "And y")

    async def script(app, pilot, type_):
        assert "Running ls" in screen(app) and "Waits until the swarm is done" in screen(app) and "1 waiting" in screen(app)
        swarmd.jobs["j0"] = DONE
        await pilot.pause(0.4)
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and app.turns[1].job == "j1" and "waiting" not in screen(app)
    drive(swarmd, tmp_path, script)


def test_a_history_that_cannot_be_read_does_not_stop_the_app(swarmd, tmp_path):
    swarmd.chat("c", swarmd.folder, ("Set x", DONE))
    swarmd.chats["c"]["messages"] = None

    def broken(r):
        return httpx.Response(500, json={"detail": "no"}) if r.url.path == "/chats/c" and r.method == "GET" else swarmd(r)

    async def script(app, pilot, type_):
        assert "could not be read" in screen(app) and app.ready
    app_drive(broken, tmp_path, script)


def test_results_that_need_an_earlier_one_go_in_together(swarmd, tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n")
    second = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n x = 2\n-y = 3\n+y = 4\n"

    def patched(r):
        return httpx.Response(200, content=second) if r.url.path.endswith("/patches/d2") else swarmd(r)

    async def script(app, pilot, type_):
        swarmd.next = HELD
        await type_("Set x to 2")
        assert (tmp_path / "a.py").read_text() == "x = 1\n"
        swarmd.ahead, swarmd.next = True, DONE | {"frozen_digest": "d2", "attempts": [DONE["attempts"][0] | {"patch_digest": "d2"}]}
        await type_("Set y to 4")
        assert "it builds on an earlier result that is not there" in screen(app) and (tmp_path / "a.py").read_text() == "x = 1\n"     # it would not fit alone
        await type_("/apply")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 4\n" and app.kept.applied() == ["j0", "j1"]
    app_drive(patched, tmp_path, script)


def test_a_result_that_builds_on_nothing_older_goes_in_alone(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def script(app, pilot, type_):
        swarmd.next = HELD
        await type_("Set x to 2")                               # its result stays outside, and the swarm set it aside
        swarmd.next = DONE
        await type_("Set x to 2 again")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and app.kept.applied() == ["j1"]
        await type_("/apply")
        assert "nothing new to apply" in screen(app)
    drive(swarmd, tmp_path, script)


@pytest.mark.parametrize("d", [
    DONE | {"card": card("proven", wants(1, "x is 2"))}, DONE | {"card": card("unproven", wants(1, "x is 2", "unproven"))},
    DONE | {"outcome": "inconclusive", "reason": "inconclusive", "card": card("unproven", wants(1, "x is 2"))}])
def test_what_did_not_fail_goes_in_by_itself(swarmd, tmp_path, d):
    (tmp_path / "a.py").write_text("x = 1\n")
    swarmd.next = d

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and "In your folder" in screen(app)
        await type_("/undo")
        assert (tmp_path / "a.py").read_text() == "x = 1\n"
    drive(swarmd, tmp_path, script)


def test_a_design_goes_into_the_folder_though_nobody_built(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    swarmd.next = WROTE

    async def script(app, pilot, type_):
        await type_("Brainstorm a shop")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and "In your folder" in screen(app)        # the patch that the stand-in has
        await type_("/undo")
        assert (tmp_path / "a.py").read_text() == "x = 1\n"
    drive(swarmd, tmp_path, script)


PLANNED = (b"diff --git a/docs/superpowers/plans/p.md b/docs/superpowers/plans/p.md\nnew file mode 100644\nindex 0000000..ce01362\n--- /dev/null\n"
           b"+++ b/docs/superpowers/plans/p.md\n@@ -0,0 +1 @@\n+hello\n")


def test_a_patch_without_some_of_its_files():
    work = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+diff --git a/b b/b\n"
    assert patches.without(PLANNED + work, ["docs/superpowers/plans/p.md"]) == work == patches.without(work, ["b"]) and patches.without(work, []) == work


def test_the_plan_of_failed_work_goes_in_without_it(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    plan = tmp_path / "docs/superpowers/plans/p.md"
    swarmd.patches = {"d2": PLANNED}
    swarmd.next = DONE | {"outcome": "rejected", "reason": "rejected:proof", "card": card("failed", wants(1, "x is 2", "failed")),
                          "documents": {"digest": "d2", "paths": ["docs/superpowers/plans/p.md"]}}

    async def script(app, pilot, type_):
        await type_("Set x to 2")
        assert plan.read_text() == "hello\n" and (tmp_path / "a.py").read_text() == "x = 1\n" and "in your folder, without the rest" in screen(app)
        await type_("/apply")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and plan.exists()
        await type_("/undo")
        assert (tmp_path / "a.py").read_text() == "x = 1\n" and plan.exists() and "the design or plan stays" in screen(app)
    drive(swarmd, tmp_path, script)


def test_the_designs_and_plans_are_listed(swarmd, tmp_path):
    async def script(app, pilot, type_):
        await type_("/plans")
        assert "There are no designs or plans yet" in screen(app)
        await type_("Set x to 2")
        swarmd.documents = {"folder": str(Path.home() / "kept"), "documents": [
            {"path": "docs/superpowers/plans/p.md", "in_project": False, "versions": [{"version": "b" * 40, "at": "2027-01-03T10:00:00+00:00", "why": "x"}] * 2}]}
        await type_("/plans")
        assert all(x in screen(app) for x in ("p.md · 2 versions", "2027-01-03 10:00", "not in the project any more", "~/kept"))
    drive(swarmd, tmp_path, script)


def test_a_failed_result_can_be_taken_anyway_and_nothing_builds_on_it(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    failed = DONE | {"outcome": "rejected", "reason": "rejected:proof", "card": card("failed", wants(1, "x is 2", "failed"))}

    async def script(app, pilot, type_):
        swarmd.next = failed
        await type_("Set x to 2")
        assert "/apply puts it in anyway" in screen(app) and (tmp_path / "a.py").read_text() == "x = 1\n"
        await type_("/diff")
        assert isinstance(app.screen, DiffScreen)
        await pilot.press("escape")
        await type_("/apply")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and "In your folder, although it failed" in screen(app)
        looked = swarmd.did("POST", "/folder")
        await type_("/undo")
        assert (tmp_path / "a.py").read_text() == "x = 1\n" and looked and swarmd.did("POST", "/folder") == looked + 1
        swarmd.next, swarmd.ahead = DONE, True                  # the next one started without it
        await type_("Try again")
        assert (tmp_path / "a.py").read_text() == "x = 2\ny = 3\n" and app.kept.applied() == ["j1"]
        assert "Not in your folder, because it failed" in screen(app) and "puts it in anyway" not in screen(app)     # that was about the last one
    drive(swarmd, tmp_path, script)


def test_the_screenshots_of_a_result(swarmd, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("swarm.tui.app.typer.launch", lambda path: opened.append(path) or 0)
    swarmd.next = DONE | {"card": card("unproven", wants(1, "good looking", "unproven", "only you can tell", "look"), shots=[{"n": 1, "digest": "d" * 64}])}

    async def script(app, pilot, type_):
        await type_("/shots")
        assert "There are no screenshots" in screen(app)
        await type_("Make it good looking")
        assert "good looking (see the screenshot: /shots)" in screen(app) and opened == []
        await type_("/shots")
        assert "1 screenshot of the latest result" in screen(app)
        [file] = opened
        assert file.endswith("requirement-1.png") and Path(file).read_bytes() == b"\x89PNG" and not Path(file).is_relative_to(tmp_path / "home")
    drive(swarmd, tmp_path, script)


# ---- the card ----

def on_card(width=100, **over) -> list[str]:
    """The lines of the card, below what the agent said."""
    d = DONE | {k: over.pop(k) for k in ("card", "outcome", "reason") if k in over}
    lines = [x.rstrip() for x in words(feed.swarm(d, files=over.pop("files", [("a.py", 2, 1)]), **over), width).splitlines()]
    return lines[next(i for i, x in enumerate(lines) if "I set x" in x) + 2:]


def test_the_card_of_one_proven_thing_is_short():
    assert on_card(card=card("proven", wants(1, "x is 2")), applied=True) == [
        "● Proven  1 agent · 1m 05s · about $0.12 of plan use, not charged", "  Changed   a.py +2 −1", "  Proven    x is 2",
        "  Unproven  nothing · Assumed: nothing", "  Checks    tests: 4 pass", "  In your folder · /diff shows the changes · /undo takes it out"]


def test_a_card_with_everything_on_it():
    full = card("failed", wants(1, "show the likely moves", "failed", "", expect="three moves come back"), wants(2, "good looking", "unproven", "only you can tell", "look"),
                wants(3, "the old settings stay", proof="keeps"), assumed=["three moves are enough"], risks=["slow on small computers"], shots=[{"n": 2, "digest": "x"}], left_out=2237)
    out = "\n".join(on_card(120, card=full, outcome="rejected", reason="rejected:proof", files=[(f"chessapp/{i}.py", 1, 1) for i in range(3)] + [("frontend/src/ui/a.tsx", 5, 0)]))
    for want in ("● 1 of 3 failed", "Changed   4 files in chessapp and frontend/src +8 −3 · 2,237 ignored files left out",
                 "Failed    1  show the likely moves (expected: three moves come back)", "Unproven  2  good looking (see the screenshot: /shots)",
                 "Proven    3  the old settings stay (still as before)", "Assumed   three moves are enough", "Risk      slow on small computers (the checker thinks so",
                 "Not in your folder, because it failed · /diff shows the changes · /apply puts it in anyway"):
        assert want in out, out
    known = "\n".join(on_card(120, card=full | {"risks": ["Nobody checked it.", "slow"], "known": 1}))
    assert "Risk      Nobody checked it.\n" in known and "slow (the checker thinks so" in known


def test_the_card_never_says_more_than_is_known():
    still = on_card(card=card("unproven", wants(1, "x is 2"), checks=[{"name": "tests", "ok": None, "text": "1 of 4 fail, as before"}]), outcome="inconclusive", reason="inconclusive", applied=True)
    assert "Proven, but some tests still fail" in still[0] and "In your folder, some tests still fail" in still[-1]
    old = on_card(applied=True)
    assert len(old) == 3 and not any("roven" in x for x in old)             # of before there were requirements: no alarm
    assert "This conversation has no folder" in on_card(folder=False)[-1] and "/apply" not in on_card(newest=False)[-1]
    assert "Failed" in on_card(card=card("failed", checks=[{"name": "tests", "ok": False, "text": "2 of 4 fail"}]), outcome="rejected", reason="rejected:correctness")[0]


@pytest.mark.parametrize("width", [60, 80])
def test_the_card_fits_a_narrow_terminal(width):
    out = on_card(width, card=card("unproven", wants(1, "show the likely moves with how likely each of them is, next to the board", "unproven", "it changed its answer"), wants(2, "x")), applied=True)
    assert all(len(x) <= width for x in out) and all(x.startswith(("●", "  ")) for x in out)          # wrapped lines stay under their own column


def test_an_agent_cannot_break_the_card():
    evil = "a\x1b[2Jb\r\n\n" + "long " * 200
    out = on_card(card=card("failed", wants(1, evil, "failed", evil), assumed=[evil], risks=[evil], checks=[{"name": evil, "ok": False, "text": evil}]), files=[])
    assert not any(c in "".join(out) for c in "\x1b\r") and len(out) < 25


# ---- turns that are no agent's ----

def test_the_proof_writer_and_the_checker_say_what_they_do():
    flint = agent("Flint", "succeeded", patch_digest="d1")
    proof, checker, merge = agent("Proof writer", role="proof"), agent("Checker", role="check", parent_digest="d1"), agent("Put together", kind="merge", role="merge", source=None)
    says = lambda *a, **over: words(feed.swarm(job(attempts=a, **over)))  # noqa: E731
    assert "Proof writer  Claude Code · spare · writes hidden tests" in says(proof)
    assert "checks Flint's result" in says(flint, checker) and "puts the parts together" in says(flint, merge)
    assert "Checker  Claude Code · spare · checks the joined result" in says(flint, merge | {"patch_digest": "d2"}, checker | {"parent_digest": "d2"})      # code joined it, nobody's
    ended = says(flint, proof | {"state": "succeeded", "ended_at": T0, "steps": [step("run", "ls")]}, checker | {"state": "succeeded", "ended_at": T0})
    assert "worked on the hidden tests" in ended and "checked Flint's result" in ended and ended.count("steps") + ended.count("1 step") == 1
    now = lambda *a: feed.orchestrator(job(attempts=a))  # noqa: E731
    seen = {"evidence": [{"digest": "d1", "stage": "screen", "verdict": "pass", "stages": {}}]}
    assert now(proof) == "waits for the proofs" and now(proof, agent()) == "waits for Flint" and now(proof, agent(), agent("Opal")) == "waits for 2 agents"
    assert feed.orchestrator(job(attempts=[flint, checker], **seen)) == "checking the result" and feed.orchestrator(job(attempts=[flint, merge], **seen)) == "putting the parts together"
    assert [feed.verdict({}, a)[0] for a in (proof, checker)] == ["writes hidden tests", "checks the result"]


def test_they_are_not_counted_and_what_code_put_together_has_the_words_of_all():
    parts = [agent(n, "succeeded", patch_digest=p, summary=f"{n} did it.", agent_id=n.lower()) for n, p in (("Beryl", "p1"), ("Jade", "p2"))]
    d = DONE | {"attempts": [*parts, agent("Proof writer", "succeeded", role="proof"), agent("Put together", "succeeded", kind="merge", role="merge", source=None, patch_digest="d1")]}
    out = words(feed.swarm(d))
    assert "Beryl: Beryl did it." in out and "Jade: Jade did it." in out and "2 agents" in out
    s = in_world("j", d)
    assert "2 agents" in views.swarm_row(s, d["now"], 0, {"j": d}).plain
    n = next(n for n in graph.tree(world(s), {"j": d}, {}).all() if n.level == 2 and n.rows[0].parts[1][0] == "Put together")
    assert n.helper and n.rows[1].parts[0][0] == "puts the parts together"


def test_a_broken_memory_is_an_empty_one(tmp_path):
    from swarm.tui.kept import Kept
    for text in ("", "[]", "{", '{"applied": 3, "ask": "x"}'):
        (tmp_path / "tui.json").write_text(text)
        k = Kept(tmp_path)
        assert k.applied() == [] and not k.ask
        k.mark(["a", "b"], True)
        k.mark(["a"], False)
        assert k.applied() == ["b"]


def test_a_command_for_the_shell_starts_no_swarm(swarmd, tmp_path):
    async def script(app, pilot, type_):
        await type_("! pebble-swarm connect codex --name spare")
        assert "/login codex spare" in screen(app) and swarmd.sent() == []
        await type_("pebble-swarm stop")
        assert swarmd.sent() == []
        await type_("pebble-swarm is slow when it starts, find out why")
        assert len(swarmd.sent()) == 1
    drive(swarmd, tmp_path, script)


def test_it_says_why_an_agent_stopped_and_who_checks_whom():
    first = agent(state="succeeded", patch_digest="d1")
    d = job("closed", [first, agent("Opal", "lost", lost_reason="superseded"), agent("Onyx", "lost", lost_reason="login_expired"),
                       agent("Jade", "succeeded", parent_digest="d1", patch_digest="d2", summary="All there.")],
            outcome="accepted", frozen_digest="d2", evidence=[{"digest": x, "stage": "screen", "verdict": "pass", "stages": {}} for x in ("d1", "d2")])
    out = words(feed.swarm(d))
    assert "not needed: another result was ready" in out and "needs a new sign-in" in out and "checks Flint's result" in out
    assert "All there." in out and "stopped" not in out


def test_a_message_waits_for_the_swarm_and_esc_stops_both(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = job(attempts=[agent(steps=[step("run", "ls", None)])])
        await type_("One")
        assert "Running ls" in screen(app) and "esc to stop" in screen(app)
        await type_("Two")
        assert len(swarmd.sent()) == 2 and "1 waiting" in screen(app) and "Waits until the swarm is done" in screen(app)
        swarmd.jobs["j0"] = DONE
        await pilot.pause(0.4)
        assert app.turns[1].job == "j1" and len(swarmd.chats) == 1
        await type_("Three")
        await pilot.press("escape")
        await pilot.pause(0.4)
        assert ("POST", "/jobs/j1/cancel", None) in swarmd.asked and app.working() is None
        assert app.turns[2].state == "dropped" and "Taken back" in screen(app) and len(swarmd.jobs) == 2
    drive(swarmd, tmp_path, script)


def test_leaving_while_something_is_asked_is_no_error(swarmd, tmp_path):
    """The widgets go before the work beside them ends."""
    async def script(app, pilot, type_):
        await type_("One")
        app._running = False                    # as when it closes
        for w in ("#foot", "#feed"):
            await app.query_one(w).remove()
        await asyncio.sleep(0.3)
    swarmd.next = job(attempts=[agent(steps=[step("run", "ls", None)])])
    drive(swarmd, tmp_path, script)


def with_team(swarmd, working=True) -> dict:
    """A swarm of the folder where Flint works, or has worked."""
    d = job(attempts=[agent("Orchestrator", "succeeded", role="route", id="r1", agent_id="o", summary="Flint does it."),
                      agent("Flint", "running", [step("run", "ls", None)], id="a1", agent_id="f")])
    done = d | {"state": "closed", "outcome": "no_candidate", "reason": "answered"}
    c = swarmd.chat("c", swarmd.folder, ("Set x", d if working else done))
    c["agents"] = [{"id": "o", "name": "Orchestrator", "kind": "orchestrator", "source": "spare", "working": False},
                   {"id": "f", "name": "Flint", "kind": "worker", "source": "spare", "working": working}]
    swarmd.people = {"o": person(d, d["attempts"][0], "j0"), "f": person(d, d["attempts"][1], "j0", working=working)}
    swarmd.world = world(in_world("j0", d if working else done, "chess", swarmd.folder))
    return c


def test_an_agent_whose_name_has_several_words(swarmd, tmp_path):
    c = with_team(swarmd)
    c["agents"] += [{"id": "b", "name": "Flint Big", "kind": "worker", "source": "spare", "working": False}]

    async def script(app, pilot, type_):
        for text, to in (("@flint big, use tabs", ("use tabs", "b")), ("@Flint use tabs", ("use tabs", "f")), ("@Flint Bigger", ("Bigger", "f")), ("@Flint", ("@Flint", None))):
            said, member = app.addressed(text)
            assert (said, member and member["id"]) == to
        await type_("/model Flint Big nonsense more words")
        assert "flint big" in screen(app)                                      # who there is to choose from
    drive(swarmd, tmp_path, script)


def test_one_agent_can_be_written_to_by_name(swarmd, tmp_path):
    c = with_team(swarmd)

    async def script(app, pilot, type_):
        await pilot.press("@", "f")
        assert "@Flint" in screen(app) and "it hears you at once" in screen(app)
        await pilot.press("tab")
        assert app.prompt.text == "@Flint "
        await type_("@flint, use tabs")
        assert swarmd.sent()[-1][1] | {"message_id": 0} == {"text": "use tabs", "strategy": "orchestrated", "sources": None, "message_id": 0, "to": "f"}
        assert "❯ @Flint use tabs" in screen(app) and "Flint gets this in a moment" in screen(app)
        c["messages"][-1] |= {"state": "told", "told_at": T0, "attempt_id": "a1"}
        await pilot.pause(0.3)
        assert "Flint was told" in screen(app) and len(swarmd.jobs) == 1
        await type_("@orchestrator what now")
        await type_("@nobody what now")
        assert [(b["to"], b["text"]) for _, b in swarmd.sent()[1:]] == [(None, "what now"), (None, "@nobody what now")]
        c["messages"][-1] |= {"state": "failed", "facts": {"failed": "The folder is gone"}}
        await pilot.pause(0.3)
        assert "The folder is gone" in screen(app)
    drive(swarmd, tmp_path, script)


def test_what_is_written_in_another_window_is_seen_too(swarmd, tmp_path, monkeypatch):
    c = with_team(swarmd, working=False)

    async def script(app, pilot, type_):
        swarmd.start(c, swarmd.say(c, "From the other window"), DONE)
        await pilot.pause(0.6)
        assert "❯ From the other window" in screen(app) and "Done, tests pass" in screen(app) and swarmd.sent() == []
    drive(swarmd, tmp_path, script)


def test_a_message_is_sent_once_even_if_the_answer_was_lost(swarmd, tmp_path):
    lost = []

    def flaky(r):
        answer = swarmd(r)
        if r.method == "POST" and r.url.path == "/chats" and not lost:
            lost.append(1)
            raise httpx.ReadTimeout("gone")
        return answer

    async def script(app, pilot, type_):
        await type_("Set x")
        await pilot.pause(0.5)
        assert len(app.turns) == 1 and app.turns[0].job == "j0" and len(swarmd.jobs) == 1 and screen(app).count("❯ Set x") == 1
    app_drive(flaky, tmp_path, script)
    (_, a), (_, b) = swarmd.sent()
    assert a == b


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


def test_new_starts_anew_in_the_same_swarm(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = job(attempts=[agent()])
        await type_("Set x")
        await type_("/new")
        assert "still working" in screen(app) and len(app.turns) == 1
        swarmd.jobs["j0"], swarmd.next = DONE, DONE
        await pilot.pause(0.3)
        await type_("/new")
        assert app.turns == [] and "Set x" not in screen(app) and "new agents" in screen(app)
        await pilot.pause(0.3)
        assert app.turns == []                                  # what was said before does not come back
        await type_("Set z")
        assert len(swarmd.chats) == 1 and [t.text for t in app.turns] == ["Set z"]
    drive(swarmd, tmp_path, script)


def test_resume_brings_back_a_conversation_without_a_folder(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    swarmd.chat("abcdef0123", None, ("Set x", DONE))

    async def script(app, pilot, type_):
        assert app.turns == []
        await type_("/resume")
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert "❯ Set x" in screen(app) and "Done, tests pass" in screen(app)
        await type_("Go on")
        assert swarmd.sent()[0][0] == "/chats/abcdef0123/messages"
        await type_("/new")
        assert app.turns == [] and "Set x" not in screen(app) and not app.started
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


def test_the_agent_view_goes_from_swarm_to_agent_to_its_terminal(swarmd, tmp_path):
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        app.prompt.fill("half a thought")
        await pilot.press("tab")
        await pilot.pause(0.3)
        out = screen(app)
        assert isinstance(app.screen, Agents) and "2 swarms · 1 agent working" in out
        assert all(x in out for x in ("Fix rounding", "Old one", "Flint", "Opal", "its changes passed"))
        assert app.project == "new" and app.agent == "Opal" and "$ pytest -q" in out          # the working agent is chosen
        await pilot.press("up")
        await pilot.pause(0.2)
        assert app.agent == "Flint" and "Edited a.py  +2 −1" in screen(app) and "Orchestrator  Round the total once" in screen(app)
        await pilot.press("enter")
        await pilot.pause(0.3)
        out = screen(app)
        assert isinstance(app.screen, Panel) and "I look first" in out and "Rounded once." in out and "its changes passed" in out
        await pilot.press("ctrl+d")
        await pilot.pause(0.1)
        assert isinstance(app.screen, DiffScreen) and "+y = 3" in screen(app)
        await pilot.press("escape", "right")
        await pilot.pause(0.3)
        assert app.agent == "Opal" and "$ pytest -q" in screen(app)
        await pilot.press("ctrl+d")
        await pilot.pause(0.1)
        assert isinstance(app.screen, Panel) and "no changes to show" in screen(app)
        await pilot.press("escape", "left", "down")
        await pilot.pause(0.3)
        assert app.project == "old" and "I set x to 2." in screen(app)
        await pilot.press("escape")
        assert len(app.screen_stack) == 1 and app.prompt.text == "half a thought"
    drive(swarmd, tmp_path, script)


def test_who_starts_to_scroll_up_is_not_pulled_back(swarmd, tmp_path):
    two_swarms(swarmd)
    d = swarmd.jobs["new"]
    d["attempts"][1]["steps"] = [step("run", f"echo {i}", None if i == 99 else True) | {"id": i} for i in range(100)]

    async def script(app, pilot, type_):
        await type_("/agents")
        shown = app.screen.query_one(terminal.Terminal)
        shown.focus()
        assert shown.scroll_offset.y == shown.max_scroll_y > 40
        await pilot.press("pageup")
        for _ in range(8):                      # it is redrawn while the page moves
            app.screen.draw()
            await pilot.pause(0.02)
        await pilot.pause(0.4)
        assert shown.scroll_offset.y < shown.max_scroll_y - 20
    drive(swarmd, tmp_path, script)


def test_who_scrolls_up_just_as_something_arrives_is_not_pulled_back(swarmd, tmp_path):
    two_swarms(swarmd)
    swarmd.jobs["new"]["attempts"][1]["steps"] = [step("run", f"echo {i}", True) | {"id": i} for i in range(100)]

    async def script(app, pilot, type_):
        await type_("/agents")
        shown = app.screen.query_one(terminal.Terminal)
        assert shown.scroll_offset.y == shown.max_scroll_y > 40
        terminal.stay_at_end(shown)             # something arrives, and the reader moves right after it is drawn
        shown.call_after_refresh(shown.scroll_to, y=0, animate=False, immediate=True)
        await pilot.pause(0.3)
        assert shown.scroll_offset.y < shown.max_scroll_y - 20
    drive(swarmd, tmp_path, script)


def test_the_chat_is_at_its_end_after_a_look_at_the_graph(swarmd, tmp_path):
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        box = app.query_one("#feed")

        async def meanwhile():
            """Something long arrives while another view is open."""
            await pilot.press("tab")
            await pilot.pause(0.1)
            assert len(app.screen_stack) == 2
            terminal.stay_at_end(box)
            await box.mount(Static("\n".join("a long result" for _ in range(80))))
            await pilot.pause(0.1)
            terminal.stay_at_end(box)
            await pilot.press("escape")
            await pilot.pause(0.3)
        await meanwhile()
        assert box.max_scroll_y > 40 and box.scroll_offset.y == box.max_scroll_y
        await meanwhile()
        assert box.scroll_offset.y == box.max_scroll_y
        app.say("one more")                             # and what is added right before they look elsewhere
        await pilot.pause(0.1)
        terminal.stay_at_end(box)
        await pilot.press("tab")
        await box.mount(Static("\n".join("and more" for _ in range(30))))      # as the block of a message that was just sent
        await pilot.pause(0.1)
        terminal.stay_at_end(box)
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert box.scroll_offset.y == box.max_scroll_y
        box.scroll_to(y=20, animate=False)              # who reads further up is still there afterwards
        await pilot.pause(0.1)
        await meanwhile()
        assert box.scroll_offset.y == 20
    drive(swarmd, tmp_path, script)


def test_an_agent_is_written_to_on_its_page_while_it_works(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.tui.views.LOOK_S", 0.05)
    monkeypatch.setattr("swarm.tui.views.LIVE_S", 0.05)
    c = with_team(swarmd)

    async def script(app, pilot, type_):
        await type_("/agents")
        await pilot.press("enter")
        await pilot.pause(0.2)
        page = app.screen
        assert isinstance(page, Panel) and "Tell Flint something: it hears you while it works" in screen(app)
        await pilot.press(*"use", "space", *"tabs", "enter")
        await pilot.pause(0.2)
        assert "You  use tabs" in screen(app) and "Flint gets this in a moment" in screen(app)
        assert swarmd.sent()[-1] == ("/chats/c/messages", swarmd.sent()[-1][1]) and swarmd.sent()[-1][1]["to"] == "f"
        m = {k: v for k, v in c["messages"][-1].items() if k not in ("to", "to_name")}
        swarmd.people["f"]["messages"] = [m | {"state": "told", "told_at": T0, "attempt_id": "a1"}]
        await pilot.pause(0.2)
        assert screen(app).count("use tabs") == 1 and "in a moment" not in screen(app) and page.sent == []
        await pilot.press("up")                                 # what was written before; the terminal scrolls only while nothing was
        await type_("nothing")                                  # the chat's own prompt is another one
        for text, said in (("/stop", "Stopping the swarm"), ("/new", "work in the chat")):
            page.query_one(Prompt).fill(text)
            page.query_one(Prompt).focus()
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert said in screen(app)
        assert ("POST", "/jobs/j0/cancel", None) in swarmd.asked
        await pilot.press("escape", "escape")
        await pilot.pause(0.3)
        assert "❯ @Flint use tabs" in screen(app)               # the chat knows it, too
    drive(swarmd, tmp_path, script)


def test_a_message_to_an_agent_is_not_lost_if_it_was_refused(swarmd, tmp_path):
    with_team(swarmd, working=False)

    def refuses(r):
        return httpx.Response(409, json={"detail": "Flint is gone"}) if r.method == "POST" and r.url.path.endswith("/messages") else swarmd(r)

    async def script(app, pilot, type_):
        app.agent = "f"
        app.push_screen(Panel("f"))
        await pilot.pause(0.2)
        assert "Give Flint something to do, or ask it" in screen(app)
        await pilot.press("h", "i", "enter")
        await pilot.pause(0.2)
        assert "Flint is gone" in screen(app) and app.screen.query_one(Prompt).text == "hi"
    app_drive(refuses, tmp_path, script)


def test_an_agent_that_takes_no_messages_has_no_prompt(swarmd, tmp_path):
    with_team(swarmd, working=False)
    swarmd.people["f"]["can_talk"] = False

    async def script(app, pilot, type_):
        await type_("/agents")
        app.push_screen(Panel("f"))
        await pilot.pause(0.3)
        assert not app.screen.query_one("#tell").display and "takes no messages any more" in screen(app)
        await pilot.press("x", "enter", "up", "left")
        await pilot.pause(0.3)
        assert app.agent == "o" and swarmd.sent() == [] and app.screen.query_one("#tell").display
    drive(swarmd, tmp_path, script)


def test_a_terminal_shows_commands_with_their_output():
    long = "\n".join(f"line {i}" for i in range(20))
    t = {"id": "t1", "job_id": "j", "state": "running", "role": "work", "source": "spare", "started_at": T0, "ended_at": None, "ended_by": None,
         "lost_reason": None, "from": "you", "task": "Fix it", "summary": "", "error": None, "patch_digest": None, "verdict": None, "vitals": {},
         "steps": [step("run", "ls -l", True) | {"id": 1, "output": long}, step("test", "pytest", False, "2 failed") | {"id": 2},
                   step("read", "a.py") | {"id": 3, "output": "secret"}, step("run", "sleep 9", None) | {"id": 4}]}
    said = {"id": "m1", "position": 1, "text": "Use tabs", "at": T0, "job_id": None, "attempt_id": "t1", "facts": {}, "told_at": T0, "state": "told"}
    d = {"id": "f", "name": "Flint", "turns": [t], "messages": [said]}

    def out(everything=False, **over):
        return words(Group(*(e.draw() for e in terminal.entries(d | over, 0, everything))))
    short, full = out(), out(True)
    assert "You  Fix it" in short and "$ ls -l" in short and "12 lines before" in short and "line 11" not in short and "line 19" in short
    assert "$ pytest  2 failed" in short and "Read a.py" in short and "secret" not in short and "secret" in full and "line 0" in full
    assert short.index("Fix it") < short.index("Use tabs") < short.index("ls -l")
    done = t | {"state": "succeeded", "ended_at": "2026-12-27T10:01:05+00:00", "summary": "All **good**.", "patch_digest": "d", "verdict": "pass"}
    assert "All good." in out(turns=[done]) and "its changes passed  1m 05s" in out(turns=[done])
    lost = t | {"state": "lost", "ended_at": T0, "lost_reason": "usage_limit"}
    assert "its login reached its limit" in out(turns=[lost])
    waits = said | {"attempt_id": None, "told_at": None, "state": "waiting"}
    assert "waits until the swarm is done" in out(messages=[waits])
    old = said | {"state": "started", "job_id": "long ago", "at": "2026-12-26T10:00:00+00:00"}
    assert "Use tabs" not in out(messages=[old]) and "starting" in out(messages=[old | {"at": "2026-12-28T10:00:00+00:00"}])
    evil = "a\x1b]0;owned\x07\x1b[2Jb\r"
    bad = t | {"task": evil, "summary": evil, "error": evil, "state": "succeeded", "steps": [step(k, evil, detail=evil) | {"id": k, "output": evil} for k in ("say", "run", "edit")]}
    assert not any(c in out(True, turns=[bad], name=evil, messages=[said | {"text": evil}]) for c in "\x1b\x07\r")


def test_a_row_of_a_view_is_not_a_command(swarmd, tmp_path):
    """Enter on a row of the agent view also ran the closed menu's first line, as `/None login`."""
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        await pilot.press("/", "escape", "backspace", "tab")
        await pilot.pause(0.3)
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert isinstance(app.screen, Panel)
        app.show("chat")
        await pilot.pause(0.1)
        assert app.prompt.sent_before == [] and "/None" not in screen(app)
    drive(swarmd, tmp_path, script)


def test_the_agent_view_follows_new_work_and_keeps_what_was_chosen(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.tui.views.LOOK_S", 0.05)
    monkeypatch.setattr("swarm.tui.views.LIVE_S", 0.05)
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        await type_("/agents")
        d = team()
        d["attempts"][1]["steps"] += [step("run", f"echo {i}") | {"id": 10 + i} for i in range(60)]
        swarmd.jobs["new"] = d
        swarmd.world = world(*swarmd.world["swarms"], in_world("newer", job(), "newer-one"))
        await pilot.pause(0.4)
        view = app.screen
        shown = view.query_one(terminal.Terminal)
        assert "$ echo 59" in screen(app) and "$ echo 1\n" not in screen(app)          # at the end, so it goes along
        assert app.project == "new" and view.column("swarms").chosen == "new" and "Newer one" in screen(app)
        await pilot.press("right", "pageup", "pageup")
        await pilot.pause(0.3)
        at = shown.scroll_offset.y
        d["attempts"][1]["steps"] += [step("run", "pwd", None) | {"id": 99}]
        await pilot.pause(0.3)
        assert shown.scroll_offset.y == at and "$ pwd" not in screen(app)                  # a reader stays where they are
        await pilot.press("end")
        await pilot.pause(0.3)
        assert "$ pwd" in screen(app)
        await pilot.press("left", "up")
        view.draw()                     # a redraw right after the key, before any message about it
        assert view.column("team").chosen == app.agent == "Flint"
        swarmd.down = True
        await pilot.pause(0.3)
        assert "Reconnecting" in screen(app) and "Edited a.py" in screen(app)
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
    monkeypatch.setattr("swarm.tui.views.LIVE_S", 0.05)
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
        for keys in (["tab"], ["enter"], ["escape", "g"], ["down", "up", "left", "right"], ["escape"]):
            await pilot.press(*keys)
            await pilot.pause(0.3)
            assert not any(c in screen(app) for c in "\x1b\x07\r"), keys
    drive(swarmd, tmp_path, script)


# ---------------------------------------------------------------- the graph


def drawn(w, details=None, opened=None, size=(150, 40), chosen=None) -> tuple[graph.Layout, graph.Picture, str]:
    layout, picture = graph.Layout(), graph.Picture()
    picture.w, picture.h = size
    layout.show(graph.tree(w, details or {}, opened or {}), size[0])
    layout.settle()
    if chosen:
        picture.reveal(layout, chosen)
        while picture.step():
            pass
    rows = picture.draw(layout, chosen)
    assert len(rows) == size[1] and all(sum(s.cell_length for s in r) == size[0] for r in rows)
    return layout, picture, "\n".join("".join(s.text for s in r) for r in rows)


def many(n) -> dict:
    d = job("closed", [agent(x, "succeeded") for x in ("Flint", "Opal", "Jasper")], outcome="accepted")
    out = [in_world(f"j{i}", d, f"swarm-{i}") for i in range(n)]
    for i, s in enumerate(out):
        s["agents"] = [a | {"id": f"{i}{a['id']}"} for a in s["agents"]]
        s["agents"][1]["built_on"] = s["agents"][0]["id"]
    return world(*out)


def busy_team() -> dict:
    """Two that build, one that checks the first; every one with work of each sort."""
    work = [step(k, f"src/{k}{i}.py", detail="+2 −1" if k == "edit" else "") | {"id": n} for n, (k, i) in
            enumerate((k, i) for k in ("say", "read", "edit", "run", "test") for i in range(5))]
    return job(attempts=[agent("Flint", "succeeded", work, patch_digest="d1"), agent("Opal", "lost", work, lost_reason="usage_limit"),
                         agent("Jasper", "running", work, parent_digest="d1")], name="x", goal="Build a chess app with a clock for each player",
               evidence=[{"digest": "d1", "stage": "screen", "verdict": "pass", "stages": {}}])


def busy_world(d) -> dict:
    w = in_world("j", d, "x")
    w["agents"][2]["built_on"] = "Flint"
    return world(*many(6)["swarms"], w)


ALL = {"j": True, "j/Flint": True, "j/Opal": True, "j/Jasper": True} | {f"j{i}": True for i in range(6)}


@pytest.mark.parametrize("width", [80, 110, 150, 260])
def test_the_boxes_of_a_tree_stand_in_columns_and_nothing_crosses_them(width):
    d = busy_team()
    layout, picture, _ = drawn(busy_world(d), {"j": d}, ALL, size=(width, 200))
    nodes = list(layout.nodes.values())
    assert {n.kind for n in nodes} == {"root", "swarm", "agent", "work"}
    for n in nodes:
        assert n.parent is None or n.level > n.parent.level
        assert n.top <= n.y and n.y + n.h <= n.top + n.tall
        for m in nodes:             # a line from n to a kid runs in the rows of n's branch, right of n: nobody else is there
            if m is not n and m not in n.all() and n not in m.all():
                assert m.top + m.tall <= n.top or n.top + n.tall <= m.top or m.level < n.level and n.parent is not m.parent, (n.id, m.id)
    for level, (x, w) in enumerate(zip(layout.xs, layout.widths)):
        assert level == 0 or x == layout.xs[level - 1] + layout.widths[level - 1] + graph.GUTTER + layout.lane * (level == 3)
        column = sorted((n.y, n.h) for n in nodes if n.level == level)
        assert all(a + h <= b for (a, h), (b, _) in zip(column, column[1:]))
    assert len({n.level for n in nodes if n.kind == "work"}) == 1
    assert layout.w <= width or layout.widths == [graph.WIDTHS[k][0] for k in ("root", "swarm", "agent", "work")]


def test_a_tree_says_who_did_what():
    d = busy_team()
    layout, _, out = drawn(busy_world(d), {"j": d}, ALL, size=(170, 200))
    for want in ("Build a chess app with", "Flint", "Claude Code · spare", "changes passed", "checks Flint", "its login reached", "Agents 21",
                 "Read 5 files", "Edited 5 files", "2 earlier", "edit4.py", "+2 −1", "Ran 5 commands", "Tested 5 times", "builds on Flint"):
        assert want in out or want == "its login reached" and "login reached its limit" in out, want
    assert "read1.py" not in out and "read2.py" in out
    assert [k.kind for k in layout.nodes["j/Flint"].kids] == ["work"] * 4
    assert "Next agents" not in out and {n.level for n in layout.nodes.values() if n.kind == "agent"} == {2}
    assert {k.colour for k in layout.nodes["j/Opal"].all()} == {layout.nodes["j/Opal"].colour, GREEN}       # the test passed
    names = {n.agent: n.rows[0].parts[1][1] for n in layout.nodes.values() if n.swarm == "j" and n.kind == "agent"}
    assert names == {"Flint": agent_colour(0), "Opal": agent_colour(1), "Jasper": agent_colour(2)}
    again, _, same = drawn(busy_world(d), {"j": d}, ALL, size=(170, 200))
    assert same == out
    done = d | {"state": "closed", "outcome": "accepted", "frozen_digest": "d1"}
    assert "✓ the result" in drawn(busy_world(done), {"j": done})[2]


def test_an_agent_that_puts_parts_together_names_them():
    w = many(1)
    first, second, whole = w["swarms"][0]["agents"]
    whole |= {"built_on": first["id"], "joins": [first["id"], second["id"]]}
    out = drawn(w, opened=ALL, size=(150, 60))[2]
    assert "joins Flint, Opal" in out and "builds on Flint" in out          # Opal builds on Flint; Jasper has both


def test_a_column_is_as_wide_as_what_is_in_it():
    short, long = many(2), many(2)
    long["swarms"][0]["name"] = "a-much-longer-name-for-a-swarm"
    a, b = drawn(short, size=(200, 40))[0], drawn(long, size=(200, 40))[0]
    assert b.widths[1] > a.widths[1] and b.widths[0] == a.widths[0]


def test_the_newest_swarm_and_those_that_work_are_open_until_told_otherwise():
    w = many(4)
    w["swarms"][1]["state"] = "open"
    layout, _, out = drawn(w)
    assert [n.id for n in layout.nodes.values() if n.kind == "swarm"] == ["j3", "j2", "j1", "j0"]       # the one that was active last comes first
    assert {n.swarm for n in layout.nodes.values() if n.kind == "agent"} == {"j1", "j3"} and "+3" in out
    layout, _, out = drawn(w, opened={"j3": False, "j0": True, "j1": False, "j2": True}, size=(150, 60))
    assert {n.swarm for n in layout.nodes.values() if n.kind == "agent"} == {"j0", "j2"}


def project(rounds=1, workers=2) -> tuple[dict, dict[str, dict]]:
    """A project's swarm: the orchestrator and its agents, one more in each round."""
    details, agents = {}, []
    for i in range(rounds):
        boss = agent("Orchestrator", "succeeded", role="route", id=f"r{i}", agent_id="o", vitals={"input": 5_000, "output": 200})
        crew = [agent(feed.NAMES[i + k], "succeeded", id=f"a{i}{k}", agent_id=f"w{i + k}", patch_digest=f"d{i}{k}") for k in range(workers)]
        details[f"j{i}"] = job("closed", [boss, *crew], outcome="accepted", goal=f"Message {i}", messages=[told(0, "ask", "you", f"r{i}", f"Message {i}")])
        agents = [a for a in agents if a["id"] not in [x["agent_id"] for x in (boss, *crew)]] + in_world(f"j{i}", details[f"j{i}"])["agents"]
    one = in_world(f"j{rounds - 1}", details[f"j{rounds - 1}"], "chess", "/chess")
    now = one["rounds"][0]
    one |= {"agents": sorted(agents, key=lambda a: a["role"] != "route"), "rounds": [now | {"job_id": f"j{i}", "text": f"Message {i}"} for i in range(rounds)]}
    return one, details


def test_a_project_is_one_box_with_its_orchestrator_and_the_agents_of_now():
    s, details = project(rounds=1, workers=12)
    assert sum(n.kind == "agent" for n in drawn(world(s), details, size=(150, 200))[0].nodes.values()) == 12      # all, however many
    s, details = project(rounds=3)
    layout, _, out = drawn(world(s), details, size=(150, 60))
    assert [n.id for n in layout.nodes.values() if n.kind in ("swarm", "agent")] == ["s-chess", "s-chess/w2", "s-chess/w3"]
    assert layout.nodes["s-chess"].agent == "o" and "orchestrator" in out and "Message 2" in out and "↑5k ↓200" in out and "Message 0" not in out
    assert "2 earlier agents" in out and "Flint" not in out and out.count("Jasper") == 1 and "Orchestrator" not in out
    s, details = project(rounds=9)
    _, _, out = drawn(world(s), details, size=(150, 90))
    assert "8 earlier agents" in out and "Flint" not in out and "Quartz" in out
    before = drawn(world(s), {}, size=(150, 90))[2]                     # nothing was read yet
    assert "chess" in before and "Quartz" in before and "↑5k" not in before


def test_who_is_looked_at_now_and_who_is_earlier():
    s, _ = project(rounds=3)
    ids = lambda s: [[a["id"] for a in part] for part in feed.focus(s)]             # noqa: E731
    assert [ids(s)[0], ids(s)[1], sorted(ids(s)[2])] == [["o", "w2", "w3"], [], ["w0", "w1"]]
    deciding = s | {"rounds": s["rounds"] + [s["rounds"][-1] | {"job_id": "j3"}]}       # no agent has work of the new round yet
    assert ids(deciding)[0] == ["o", "w2", "w3"]
    w0 = next(a for a in s["agents"] if a["id"] == "w0")
    w0 |= {"state": "running", "ended_at": None}                                        # whoever works is never put away
    assert "w0" in ids(s)[0]
    anew = s | {"agents": s["agents"] + [s["agents"][0] | {"id": "o2", "job_id": "j3"}]}        # after /new
    assert ids(anew)[0][0] == "o2" and "o" in ids(anew)[2]


def earlier_agents(swarmd) -> None:
    s, swarmd.jobs = project(rounds=3)
    swarmd.world = world(s)
    swarmd.people = {a["agent_id"]: person(d, a, j, name=a["name"]) for j, d in swarmd.jobs.items() for a in d["attempts"]}


def test_earlier_agents_are_in_a_bar_that_opens(swarmd, tmp_path):
    earlier_agents(swarmd)

    async def script(app, pilot, type_):
        await type_("/agents")
        page, bar = app.screen, app.screen.query_one(views.Earlier)
        assert page.column("team").ids == ["o", "w2", "w3"] and app.agent == "o"
        assert "▸ 2 earlier agents  e opens" in screen(app) and not bar.rows.display
        await pilot.press("e")
        await pilot.pause(0.2)
        assert bar.rows.has_focus and app.agent == bar.ids[0] and "▾ 2 earlier agents" in screen(app)
        await pilot.press("down")
        await pilot.pause(0.2)
        assert app.agent == bar.ids[1] and page.column("team").ids == ["o", "w2", "w3"]
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert isinstance(app.screen, Panel) and app.screen.agent == bar.ids[1]
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.screen is page and bar.open
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.screen is page and not bar.open and app.agent == "o" and page.column("team").has_focus
        await pilot.click("#earlier-line")
        await pilot.pause(0.2)
        assert bar.open
        await pilot.press("left")
        await pilot.press("right")
        await pilot.pause(0.2)
        assert page.column("team").has_focus and app.agent in ("o", "w2", "w3")
    drive(swarmd, tmp_path, script)


def test_the_graph_has_the_same_bar(swarmd, tmp_path):
    earlier_agents(swarmd)

    async def script(app, pilot, type_):
        await type_("/graph")
        page, bar = app.screen, app.screen.query_one(views.Earlier)
        assert "▸ 2 earlier agents  e opens" in screen(app) and "s-chess/w0" not in page.layout_.nodes
        await pilot.press("e")
        await pilot.pause(0.2)
        assert bar.rows.has_focus
        await pilot.press("down", "enter")
        await pilot.pause(0.2)
        assert isinstance(app.screen, Panel) and app.screen.agent == bar.ids[1]
        await pilot.press("escape")
        await pilot.pause(0.2)
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.screen is page and not bar.open
        before = page.chosen
        await pilot.press("right")
        assert page.chosen != before                # the arrows move in the tree again
    drive(swarmd, tmp_path, script)


def test_an_agent_goes_to_the_bar_when_the_next_work_begins(swarmd, tmp_path):
    earlier_agents(swarmd)

    async def script(app, pilot, type_):
        await type_("/agents")
        await pilot.press("down")
        await pilot.pause(0.2)
        assert app.agent == "w2"
        d = job("open", [agent("Amber", "running", id="a9", agent_id="w9")], goal="Next")
        s = swarmd.world["swarms"][0]
        swarmd.jobs["j3"], swarmd.people["w9"] = d, person(d, d["attempts"][0], "j3")
        s |= {"job_id": "j3", "state": "open", "rounds": s["rounds"] + [s["rounds"][-1] | {"job_id": "j3"}],
              "agents": s["agents"] + in_world("j3", d)["agents"]}
        await pilot.pause(1.4)
        assert app.screen.column("team").ids == ["o", "w9"] and app.agent == "w9" and "4 earlier agents" in screen(app)
    drive(swarmd, tmp_path, script)


def test_what_is_known_of_a_project_comes_from_all_its_rounds():
    s, details = project(rounds=2)
    d = feed.whole(s, details)
    assert [(a["id"], a["job"]) for a in feed.agents(d)] == [("o", "j1"), ("w0", "j0"), ("w1", "j1"), ("w2", "j1")]
    assert d["goal"] == "Message 1" and [m["to"] for m in d["messages"]] == ["o", "o"] and len({m["id"] for m in d["messages"]}) == 2
    assert feed.whole(s, {"j0": details["j0"]}) is None


def test_only_the_newest_swarms_are_in_the_tree():
    layout, picture, out = drawn(many(graph.SHOWN + 5), chosen=graph.ROOT)
    assert sum(n.kind == "swarm" for n in layout.nodes.values()) == graph.SHOWN and "j4" not in layout.nodes
    assert "Pebble Swarm" in out and "newest 40 of 45" in out
    for _ in range(30):             # its first box stays in sight while its branch is
        picture.move(layout, 0, 10)
        while picture.step():
            pass
        assert "Pebble Swarm" in "".join(s.text for r in picture.draw(layout) for s in r)
    assert picture.y == layout.h - (40 - graph.HEAD - 1)


def test_new_boxes_grow_from_the_left_and_the_others_move_over():
    layout = graph.Layout()
    layout.show(graph.tree(many(3), {}, {}), 150)
    root, swarm, person = (layout.nodes[i] for i in (graph.ROOT, "j2", "j2/2Flint"))
    assert root.grown > swarm.grown > person.grown
    layout.settle()
    before = layout.nodes["j1"].at
    layout.show(graph.tree(many(4), {}, {}), 150)
    assert layout.nodes["j3"].grown < 1 and layout.nodes["j1"].grown == 1 and layout.nodes["j1"].at == before != layout.nodes["j1"].y
    layout.settle()
    assert all(n.at == n.y and n.grown == 1 for n in layout.nodes.values())


def test_every_moment_of_a_tree_can_be_drawn():
    d = busy_team()
    d["goal"] = "棋盘应用 with a very" + "long" * 30 + " 时钟🎉 word\nand e\u0301"
    for size in ((0, 0), (1, 1), (7, 3), (31, 9), (120, 30)):
        layout, picture = graph.Layout(), graph.Picture()
        picture.w, picture.h = size
        layout.show(graph.tree(busy_world(d), {"j": d}, ALL), size[0])
        for tick in range(24):
            picture.move(layout, 3, 2)
            moving = layout.step() | picture.step()
            rows = picture.draw(layout, "j", tick)
            assert len(rows) == size[1] and all(sum(s.cell_length for s in r) == size[0] for r in rows), (size, tick)
        assert moving or size == (120, 30) or layout.nodes


@pytest.mark.parametrize("text, width, want", [
    ("one two three four", 9, ["one two", "three fo…"]), ("short", 9, ["short"]), ("abcdefghijkl", 6, ["abcde…"]), ("棋盘应用", 5, ["棋盘…"]), ("", 5, [""])])
def test_words_are_put_on_lines(text, width, want):
    assert graph.wrap(text, width, 2) == want


def test_the_arrows_go_to_the_parent_the_kids_and_along_a_column():
    layout, _, _ = drawn(many(3))
    assert layout.beside("j2/2Opal", -1, 0) == "j2" and layout.beside("j2", 1, 0) == "j2/2Opal"
    assert layout.beside("j2/2Flint", 1, 0) == "j2/2Flint" and layout.beside("j1", 1, 0) == "j1"
    assert layout.beside("j2/2Flint", 0, 1) == "j2/2Opal" and layout.beside("j2/2Opal", 0, 1) == "j2/2Jasper" == layout.beside("j2/2Jasper", 0, 1)
    assert layout.beside(graph.ROOT, -1, 0) == graph.ROOT and layout.beside("j2", 0, -1) == "j2"


def test_the_graph_view_opens_branches_and_an_agent(swarmd, tmp_path):
    two_swarms(swarmd)

    async def script(app, pilot, type_):
        await type_("/graph", 1.8)
        out, view = screen(app), app.screen
        assert "2 swarms · 1 agent working" in out and "Old one" in out and "The total is one" in out and "Flint" in out and "+1" in out
        assert "enter opens its terminal" not in out            # this swarm has no orchestrator
        assert view.chosen == "new" and "Set x" not in out
        await pilot.press("right")
        assert view.chosen == "new/Flint" and "its changes passed" in screen(app)
        await pilot.press("right")              # opens it, then goes in
        await pilot.pause(0.8)
        assert view.chosen == "new/Flint" and "Edited 1 file" in screen(app)
        view.choose("new/Flint/edit")
        assert "Edited a.py  +2 −1" in str(view.query_one("#about").render())
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert isinstance(app.screen, Panel) and app.screen.step == "2" and app.screen.agent == "Flint"
        await pilot.press("escape")
        assert app.screen is view
        await pilot.press("left", "space")      # closed again
        assert view.chosen == "new/Flint" and "new/Flint/edit" not in view.layout_.nodes
        await pilot.pause(0.8)
        x, y, w, h = view.picture.boxes["old"]
        await pilot.click("#canvas", offset=(x + w + 3, y + h // 2))        # its +1
        await pilot.pause(1.5)
        assert view.chosen == "old" and "old/Flint-of-old" in view.layout_.nodes and "✓ the result" in screen(app)
        await pilot.press("left", "minus", "minus")
        assert [n.kind for n in view.layout_.nodes.values()] == ["root", "swarm", "swarm"]
        await pilot.press("plus")
        assert "new/Opal" in view.layout_.nodes and "new/Flint/edit" not in view.layout_.nodes
        view.choose("old")
        await pilot.press("escape", "tab", "tab")
        await pilot.pause(0.3)
        assert isinstance(app.screen, Graph) and "old/Flint-of-old" in app.screen.layout_.nodes      # it remembers
        app.screen.choose("old")
        await pilot.press("a")
        await pilot.pause(0.2)
        assert isinstance(app.screen, Agents) and app.project == "old"
        await pilot.press("g")
        await pilot.pause(0.2)
        assert isinstance(app.screen, Graph) and app.screen.chosen == "old"
    drive(swarmd, tmp_path, script)


# ---- agents that talk


def says(second, kind, a, b, text="", of=()) -> dict:
    return told(0, kind, a, b, text, of) | {"id": f"{kind}/{a}/{b}/{second}", "at": f"2026-12-27T10:00:{second:02d}+00:00"}


def talking(said, crew=("Onyx", "Ruby"), state="open", replies=(), **over) -> tuple[dict, dict[str, dict]]:
    """A project in its second round: `crew` works, and Cobalt and Flint worked in the first. An agent X has the id aX, and its
    turn in this round tX. `replies`: who was woken to answer."""
    def one(name, state="running" if state == "open" else "succeeded", **more):
        return agent(name, state, [step("read", "a.py")], id=f"t{name}", agent_id=f"a{name}", **more)
    details = {"j0": job("closed", [one("Cobalt", "succeeded", patch_digest="p"), one("Flint", "succeeded")], outcome="accepted"),
               "j1": job(state, [one("Orchestrator", "succeeded", role="route"), *map(one, crew), *(one(n, "succeeded", role="reply", summary="Yes") | {"id": f"r{n}"} for n in replies)],
                         goal="Do it", messages=list(said), outcome="accepted" if state == "closed" else None) | over}
    s = in_world("j1", details["j1"], "chess", "/chess")
    turns = {a["id"]: a for d, j in ((details["j0"], "j0"), (details["j1"], "j1")) for a in in_world(j, d)["agents"]}
    s |= {"agents": sorted(turns.values(), key=lambda a: a["role"] != "route"), "rounds": [s["rounds"][0] | {"job_id": "j0"}, *s["rounds"]]}
    return s, details


def ends(layout) -> set[tuple[str, str, frozenset]]:
    return {(k.a.rpartition("/a")[2], k.b.rpartition("/a")[2], frozenset(i.rpartition("/a")[2] for i in k.into)) for k in layout.links}


def test_what_agents_say_is_in_their_boxes_and_joins_them_by_a_link():
    said = [says(1, "say", "tOnyx", "tRuby", "Which fields?"), says(2, "say", "tRuby", "tOnyx", "move and score"), says(3, "say", "tRuby", "tOrchestrator", "All is well")]
    s, details = talking(said[:1])
    layout, _, out = drawn(world(s), details, size=(160, 50))
    assert "→ Ruby  Which fields?" in out and "← Onyx  Which fields?" in out and out.count("◀") == 1
    assert ends(layout) == {("Onyx", "Ruby", frozenset({"Ruby"}))} and layout.lane > 0
    assert [n.id for n in layout.nodes.values() if n.kind == "agent"] == ["s-chess/aOnyx", "s-chess/aRuby"]
    s, details = talking(said)
    both, _, out = drawn(world(s), details, size=(160, 50))
    assert ends(both) == {("Onyx", "Ruby", frozenset({"Onyx", "Ruby"}))} and out.count("◀") == 2
    assert "← Ruby  All is well" in out and "→ Orchestrator  All is well" in out        # on the lines of the tree
    assert [[m.text for m in both.nodes[f"s-chess/a{n}"].said] for n in ("Onyx", "Ruby")] == [["Which fields?", "move and score"], ["move and score", "All is well"]]
    assert both.widths == layout.widths and out == drawn(world(s), details, size=(160, 50))[2]
    s, details = talking([])
    quiet, _, out = drawn(world(s), details, size=(160, 50))
    assert quiet.lane == 0 and not quiet.links and "◀" not in out


def test_who_goes_on_from_whom_is_a_link_too():
    s, details = talking([says(5, "task", "tOrchestrator", "tJasper", "join", ["tOnyx", "tRuby", "gone"])], ("Onyx", "Ruby", "Jasper", "Amber"))
    next(a for a in s["agents"] if a["name"] == "Amber")["built_on"] = "aRuby"
    layout, _, out = drawn(world(s), details, size=(160, 70))
    assert ends(layout) == {("Onyx", "Jasper", frozenset({"Jasper"})), ("Ruby", "Jasper", frozenset({"Jasper"})), ("Ruby", "Amber", frozenset({"Amber"}))}
    assert "builds on Ruby" in out


def test_an_earlier_agent_is_in_the_graph_as_long_as_it_has_a_say():
    ids = lambda s, d: [[a["name"] for a in part] for part in feed.focus(s, d)]             # noqa: E731
    s, details = talking([says(1, "handover", "aCobalt", "tRuby", "the opening book")])
    assert ids(s, details) == [["Orchestrator", "Onyx", "Ruby"], ["Cobalt"], ["Flint"]]
    layout, _, out = drawn(world(s), details, size=(160, 60))
    assert "← Cobalt  handed over: the opening" in out and "1 earlier agent" in out and layout.nodes["s-chess/aCobalt"].faint and not layout.nodes["s-chess/aRuby"].faint
    s, details = talking([says(1, "say", "tOnyx", "rFlint", "Why?"), says(2, "say", "rFlint", "tOnyx", "Because")], replies=["Flint"])
    assert ids(s, details) == [["Orchestrator", "Onyx", "Ruby"], ["Flint"], ["Cobalt"]] and "has answered" in drawn(world(s), details, size=(160, 60))[2]
    # who works in this round and answers in it, too, is told by GET /world with its answer
    s, details = talking([says(1, "say", "tOnyx", "rRuby", "Why?")], replies=["Ruby"])
    assert next(a for a in s["agents"] if a["name"] == "Ruby")["role"] == "reply" and ids(s, details)[:2] == [["Orchestrator", "Onyx", "Ruby"], []]
    ruby = next(a for a in feed.whole(s, details)["attempts"] if a["name"] == "Ruby")
    assert ruby["role"] == "work" and ruby["steps"]
    s, details = talking([says(1, "say", "tRuby", "rRuby", "Why?")], ["Ruby"], replies=["Ruby"])
    assert ids(s, details)[0] == ["Orchestrator", "Ruby"]               # also if nobody else works
    # the next round has begun, and nobody has work in it; then somebody has
    s, details = talking([says(1, "handover", "aCobalt", "tRuby", "the book")])
    s |= {"job_id": "j2", "rounds": s["rounds"] + [s["rounds"][-1] | {"job_id": "j2"}]}
    details["j2"] = job()
    assert ids(s, details)[1] == ["Cobalt"]
    details["j2"] = job(attempts=[agent("Amber", id="tAmber", agent_id="aAmber")])
    s["agents"] = s["agents"] + in_world("j2", details["j2"])["agents"]
    assert ids(s | {"agents": [a | {"state": "succeeded"} if a["job_id"] == "j1" else a for a in s["agents"]]}, details)[:2] == [["Orchestrator", "Amber"], []]


def crowd(n=8, links=30, seed=1) -> tuple[dict, dict[str, dict]]:
    crew, rng = feed.NAMES[4:4 + n], random.Random(seed)
    return talking([says(i, "say", *(f"t{x}" for x in rng.sample(crew, 2)), f"words {i} " * 9) for i in range(links)], crew)


@pytest.mark.parametrize("seed", range(12))
def test_no_link_crosses_a_box_or_runs_in_another_one(seed):
    s, details = crowd(3 + seed % 6, 2 + 2 * seed, seed)
    for opened in ({}, {f"s-chess/a{n}": False for n in feed.NAMES}):
        layout, picture, _ = drawn(world(s), details, opened, size=(170, 300))
        cells = [picture.course(k) for k in layout.links]
        assert cells and all(not (x <= cx < x + w and y <= cy < y + h) for way in cells for cx, cy in way for x, y, w, h in picture.boxes.values())
        assert max(x for way in cells for x, _ in way) < layout.xs[2] - round(picture.x) + layout.widths[2] + layout.lane
        upright = [{c for c in way[k.track:-k.track]} for k, way in zip(layout.links, cells)]
        for i, (a, k) in enumerate(zip(upright, layout.links)):
            for b, m in zip(upright[:i], layout.links):
                assert not a & b or {k.a, k.b} & {m.a, m.b} and len(a & b) == 0, (k, m)
        order = [n.id for n in layout.nodes.values() if n.kind == "agent"]
        over = max(sum(order.index(k.a) <= i < order.index(k.b) for k in layout.links) for i in range(len(order)))
        assert len({k.track for k in layout.links}) == over              # as few tracks as possible
        middle = {(n.id, n.h // 2) for n in layout.nodes.values()}
        assert not middle & {end for k in layout.links for end in ((k.a, k.rows[0]), (k.b, k.rows[1]))}


def test_every_moment_of_links_can_be_drawn():
    s, details = crowd()
    for size in ((1, 1), (7, 3), (31, 9), (120, 30)):
        layout, picture = graph.Layout(), graph.Picture()
        picture.w, picture.h = size
        layout.show(graph.tree(world(s), details, {}), size[0])
        for k in layout.links:
            picture.send(layout, k.b, k.a, GREEN, "")
        for tick in range(40):
            picture.move(layout, 3, 2)
            layout.step(), picture.step()
            rows = picture.draw(layout, layout.links[tick % len(layout.links)].a, tick)
            assert len(rows) == size[1] and all(sum(s.cell_length for s in r) == size[0] for r in rows), (size, tick)


def test_a_message_travels_along_the_link_and_shines_in_the_box():
    said = [says(1, "say", "tOnyx", "tRuby", "Which fields?"), says(2, "say", "tRuby", "tOnyx", "move and score")]
    s, details = talking(said[:1])
    layout, picture, _ = drawn(world(s), details, size=(160, 50))
    assert not any(any(n.fresh.values()) for n in layout.nodes.values())          # what was there is not news
    details["j1"]["messages"] = said
    late = graph.Layout()                       # a swarm that is only now read, or opened, has no news either
    for known, opened in ({}, {}), (details, {}), (details, {"s-chess": False}), (details, {}):
        late.show(graph.tree(world(s), known, opened), 160)
        assert not any(any(n.fresh.values()) for n in late.nodes.values())
    layout.show(graph.tree(world(s), details, {}), 160)
    assert all([bool(left) for left in layout.nodes[i].fresh.values()] == [False, True] for i in ("s-chess/aOnyx", "s-chess/aRuby"))
    for a, b in (("aOnyx", "aRuby"), ("aRuby", "aOnyx")):
        picture.send(layout, f"s-chess/{a}", f"s-chess/{b}", GREEN, "")
        heads = []
        while picture.flights:
            heads += [(row.index("◆"), y) for y, row in enumerate("".join(s.text for s in r) for r in picture.draw(layout)) if "◆" in row]
            layout.step(), picture.step()
        way = picture.course(layout.links[0])
        assert len(heads) > 2 and set(heads) <= set(way) and way.index(heads[0]) != way.index(heads[-1])
        assert (way.index(heads[0]) < way.index(heads[-1])) == (a == "aOnyx") and not picture.arrived        # the words are in the box
    layout.settle()
    assert not any(any(n.fresh.values()) for n in layout.nodes.values())


def test_new_messages_are_shown_in_words_and_in_a_replay():
    s, details = talking([says(1, "handover", "aCobalt", "tRuby", "the book"), says(3, "say", "tOnyx", "rFlint", "Why?"), says(9, "say", "rFlint", "tOnyx", "Because")],
                         state="closed", replies=["Flint"])
    d = feed.whole(s, details)
    out = [feed.message(d, m).plain[7:] for m in feed.talk(s, details, d)]
    assert out == ["Cobalt → Ruby  handed over: the book", "Onyx → Flint  Why?", "Flint → Onyx  Because"]
    details["j1"]["attempts"][-1]["started_at"] = "2026-12-27T10:00:05+00:00"
    for second, want in ((0, []), (2, ["the book"]), (4, ["the book", "Why?"]), (10, ["the book", "Why?", "Because"])):
        then, entry = replay.at(details["j1"], s, datetime.fromisoformat(T0) + timedelta(seconds=second))
        now = details | {"j1": then}
        assert [m["text"] for m in feed.talk(entry, now, feed.whole(entry, now))] == want
        layout = drawn(world(entry), now, size=(160, 80))[0]
        assert ("s-chess/aFlint" in layout.nodes) == (second >= 4) and ("s-chess/aCobalt" in layout.nodes) == (second >= 2)
    text = words(feed.swarm(details["j1"]))
    assert "answered another agent" in text and "2 agents" in text and "Yes" in text


def test_a_terminal_shows_what_agents_say_to_each_other():
    s, details = talking([])
    d = person(details["j1"], details["j1"]["attempts"][1], "j1")
    d["turns"][0]["steps"] = [step("run", "ls") | {"id": 1}, step("run", "pwd") | {"id": 2, "started_at": "2026-12-27T10:00:20+00:00"}]
    plain = words(Group(*(e.draw() for e in terminal.entries(d))))
    d["turns"][0]["said"] = [{"id": 1, "at": "2026-12-27T10:00:10+00:00", "way": "from", "name": "Ruby", "text": "Which\x1b[2J fields?"},
                             {"id": 2, "at": "2026-12-27T10:00:30+00:00", "way": "to", "name": "Ruby", "text": "move and score"}]
    out = words(Group(*(e.draw() for e in terminal.entries(d))))
    assert "Ruby" not in plain and "\x1b" not in out
    assert out.index("$ ls") < out.index("❯ Ruby  Which") < out.index("$ pwd") < out.index("→ Ruby  move and score")
    d["turns"][0] |= {"role": "reply", "state": "succeeded", "ended_at": T0, "summary": "move and score", "task": "A long prompt"}
    out = words(Group(*(e.draw() for e in terminal.entries(d))))
    assert "❯ Ruby asks  Which" in out and out.count("move and score") == 1 and "A long prompt" not in out
    del d["turns"][0]["said"]
    assert "Another agent asks  A long prompt" in words(Group(*(e.draw() for e in terminal.entries(d))))


def test_the_views_show_agents_that_talk(swarmd, tmp_path):
    text = "Which fields does it return? " * 9 + "END"
    s, swarmd.jobs = talking([says(1, "handover", "aCobalt", "tRuby", "the book"), says(3, "say", "tOnyx", "tRuby", text)])
    swarmd.world = world(s)
    swarmd.people = {a["agent_id"]: person(d, a, j) for j, d in swarmd.jobs.items() for a in d["attempts"]}

    async def script(app, pilot, type_):
        await type_("/graph", 1.5)
        page = app.screen
        assert "▸ 1 earlier agent " in screen(app) and "s-chess/aCobalt" in page.layout_.nodes
        await pilot.press("right")
        assert page.chosen == "s-chess/aRuby"           # the nearest one, in the middle
        await pilot.press("up")
        assert page.chosen == "s-chess/aOnyx" and "END" in str(page.query_one("#about").render()) and "END" in screen(app)
        await pilot.press("down", "down")
        assert page.chosen == "s-chess/aCobalt" and "handed over: the book" in str(page.query_one("#about").render())
        swarmd.jobs["j1"]["messages"].append(says(9, "say", "tRuby", "tOnyx", "All of them"))
        await soon(pilot, lambda: page.picture.flights)
        assert page.picture.flights[0].way == ["s-chess/aRuby", "s-chess/aOnyx"] and page.layout_.nodes["s-chess/aOnyx"].fresh
        await pilot.press("m")
        await pilot.pause(0.4)
        assert "Cobalt → Ruby  handed over: the book" in screen(app) and "Ruby → Onyx  All of them" in screen(app)
        await pilot.press("escape")
        await type_("/agents") if app.screen is not page else app.show("agents")
        await pilot.pause(0.5)
        assert app.screen.column("team").ids == ["aOrchestrator", "aOnyx", "aRuby", "aCobalt"] and "Cobalt  1m 05s  earlier agent" in screen(app)
    drive(swarmd, tmp_path, script, size=(150, 60))


# ---------------------------------------------------------------- running the project here


def serving(tmp_path, after=0) -> tuple[str, str]:
    """A command that serves a page, as an agent would suggest it; and its address."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "serve.py").write_text(f"import http.server, time\ntime.sleep({after})\n"
        f"http.server.HTTPServer(('127.0.0.1', {port}), http.server.SimpleHTTPRequestHandler).serve_forever()\n")
    return f'"{sys.executable}" serve.py', f"http://127.0.0.1:{port}"


def says_how(command, url="", **over) -> dict:
    how = agent(state="succeeded", summary=f"Start it like this:\n```run\n{command}\n{url}\n```")
    return job("closed", [how], outcome="no_candidate", reason="answered") | over


async def soon(pilot, true, seconds=15.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while not true():
        assert asyncio.get_running_loop().time() < end, "it did not happen in time"
        await pilot.pause(0.05)


def test_a_server_runs_here_after_a_yes_and_ends_with_stop(swarmd, tmp_path):
    command, url = serving(tmp_path, after=1)
    swarmd.next = says_how(command, url)

    async def script(app, pilot, type_):
        await type_("start local server")
        assert swarmd.sent()[0][1]["strategy"] == "orchestrated"
        out = screen(app)
        assert "Run this on your computer" in out and "serve.py" in out and url in out and "not run in a container" in out
        assert app.program is None and app.query_one("#menu").display
        await pilot.press("tab")                                            # approves nothing
        assert app.program is None
        await pilot.press("down", "enter")
        await soon(pilot, lambda: app.program)
        await pilot.pause(0.2)
        assert "does not answer yet" in screen(app) and "Running at" not in screen(app)
        await soon(pilot, lambda: app.program.url)
        await pilot.pause(0.3)
        assert f"Running at {url}" in screen(app)
        await type_("/new")
        assert f"Running at {url}" in screen(app)                           # it can still be seen
        await type_("/stop")
        await soon(pilot, lambda: not app.program.going)
        await pilot.pause(0.3)
        assert "Stopped" in screen(app) and "Running at" not in screen(app)
    drive(swarmd, tmp_path, script)


def test_enter_alone_runs_nothing_an_agent_wrote(swarmd, tmp_path):
    swarmd.next = says_how("touch ran")

    async def script(app, pilot, type_):
        await type_("start the app")
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert "It was not run" in screen(app)
        await type_("start the app")                                        # known now: no agent is needed
        assert len(swarmd.sent()) == 1 and app.query_one("#menu").display
        await pilot.press("escape")
        await type_("start the app")
        await pilot.press("down", "down", "enter")                          # unless they want one
        await pilot.pause(0.3)
        assert len(swarmd.sent()) == 2
    drive(swarmd, tmp_path, script)
    assert not (tmp_path / "ran").exists()


def test_a_question_never_takes_an_enter_meant_for_a_message(swarmd, tmp_path):
    swarmd.next = job(attempts=[agent()])

    async def script(app, pilot, type_):
        await type_("start the app")
        app.prompt.fill("and then")
        swarmd.jobs["j0"] = says_how("touch ran")
        await pilot.pause(0.4)
        assert "/run asks you again" in screen(app) and not app.query_one("#menu").display
        app.prompt.fill("")
        await type_("/run")
        await pilot.press("down", "enter")
        await soon(pilot, lambda: app.program and not app.program.going)
        await pilot.pause(0.3)
        assert "Ended" in screen(app)
    drive(swarmd, tmp_path, script)
    assert (tmp_path / "ran").exists()


def test_what_was_built_is_offered_but_not_asked_about_and_waits_for_the_files(swarmd, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    swarmd.next = DONE | {"attempts": [DONE["attempts"][0] | {"summary": "Made it.\n```run\ntouch ran\n```"}]}

    async def script(app, pilot, type_):
        await type_("/apply ask")
        await type_("build it")
        assert "/run starts it on your computer" in screen(app) and not app.query_one("#menu").display
        await type_("/run")
        assert "not in your folder yet" in screen(app) and not app.query_one("#menu").display
        await type_("/apply")
        await type_("/run")
        assert app.query_one("#menu").display
    drive(swarmd, tmp_path, script)


def test_an_own_command_and_an_address_that_is_taken(swarmd, tmp_path):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        swarmd.next = says_how("touch ran", f"http://127.0.0.1:{other.getsockname()[1]}")

        async def script(app, pilot, type_):
            await type_("/run echo hello from here; exit 4")
            await pilot.press("enter")
            await soon(pilot, lambda: app.program and not app.program.going)
            await pilot.pause(0.3)
            assert "Ended with status 4" in screen(app) and "hello from here" in screen(app)
            await type_("start the app")
            await pilot.press("down", "enter")
            await pilot.pause(0.5)
            assert "another program already answers" in screen(app)
        drive(swarmd, tmp_path, script)
    assert not (tmp_path / "ran").exists()


def test_stop_asks_which_and_leaving_ends_the_program(swarmd, tmp_path):
    swarmd.next = job(attempts=[agent()])

    async def script(app, pilot, type_):
        await type_("/run sleep 60")
        await pilot.press("enter")
        await soon(pilot, lambda: app.program)
        await type_("build it")
        await type_("/stop")
        assert app.query_one("#menu").display and app.program.going and app.working()
        await pilot.press("enter")
        await soon(pilot, lambda: not app.working())
        assert app.program.going
    app = drive(swarmd, tmp_path, script)
    assert not app.program.going


@pytest.mark.parametrize("detail", [says_how("touch ran", outcome="cancelled", reason="cancelled"), says_how("touch ran", "http://example.com")])
def test_a_bad_suggestion_is_not_offered(swarmd, tmp_path, detail):
    swarmd.next = detail

    async def script(app, pilot, type_):
        await type_("start the app")
        assert not app.query_one("#menu").display
        await type_("/run")
        assert "No agent has said yet" in screen(app)
    drive(swarmd, tmp_path, script)


def test_the_commands_do_not_load_the_screen():
    code = "import sys, swarm.app_cli; print('textual' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "False"


# ---------------------------------------------------------------- live: messages, numbers and a replay


def told(minute, kind, a, b, text="", of=(), good=None) -> dict:
    return {"id": f"{kind}/{a}/{b}/{minute}", "at": f"2026-12-27T10:0{minute}:00+00:00", "kind": kind, "from": a, "to": b, "text": text,
            "of": list(of), "good": good}


def finished() -> dict:
    """Flint and Opal work, Flint's changes pass, Jasper checks them."""
    t = "2026-12-27T10:0{}:00+00:00".format
    team = [agent("Flint", "succeeded", [step("test", "pytest", True, "4 passed") | {"ended_at": t(1)}], patch_digest="d1", ended_at=t(1), vitals={"input": 1_240_000}),
            agent("Opal", "succeeded", patch_digest="d2", ended_at=t(2)),
            agent("Jasper", "succeeded", parent_digest="d1", patch_digest="d3", started_at=t(3), ended_at=t(5))]
    screens = [{"digest": x, "stage": "screen", "verdict": v, "stages": {}, "at": t(m)} for x, v, m in (("d1", "pass", 2), ("d2", "rejected:gate", 2), ("d3", "pass", 5))]
    return job("closed", team, outcome="accepted", frozen_digest="d3", evidence=screens, goal="Fix it", messages=[
        told(0, "task", None, "Flint", "do it"), told(0, "task", None, "Opal", "do it"), told(1, "done", "Flint", None, "changes"),
        told(2, "check", None, "Flint", good=True), told(2, "check", None, "Opal", "too large", good=False),
        told(3, "task", None, "Jasper", "check this", ["Flint", "Opal"]), told(5, "done", "Jasper", None, "changes"), told(6, "result", None, "you", "accepted", ["Jasper"], True)])


def test_an_agent_shows_its_tokens_its_context_and_its_terminal():
    v = {"model": "m-1", "input": 1_240_000, "cached": 1_100_000, "output": 12_400, "context": 61_000, "compact_at": 367_000, "compactions": 2,
         "box": "swarm-agent-1", "memory": 4_100_000_000, "memory_used": 612_000_000, "calls": 1}
    d = job(attempts=[agent(vitals=v)])
    out = words(Group(*feed.stats(d, d["attempts"][0], GREEN)))
    for want in ("m-1", "1.2M in · 12k out  1.1M of them from cache", "61k, compacts at 367k", "compacted 2 times", "swarm-agent-1", "612 MB of 4.1 GB", "1 answer of"):
        assert want in out, out
    assert feed.stats(d, agent(), GREEN) == []              # nothing is made up
    assert [feed.many(n) for n in (0, 999, 1_000, 9_960, 45_300, 1_000_000)] == ["0", "999", "1k", "10k", "45k", "1M"]


def test_a_replay_knows_nothing_of_later():
    d = finished()
    s = in_world("j", d)
    t = datetime.fromisoformat("2026-12-27T10:00:30+00:00")
    then, entry = replay.at(d, s, t)
    assert [(a["name"], a["state"], a["patch_digest"], a["vitals"]) for a in then["attempts"]] == [("Flint", "running", None, {}), ("Opal", "running", None, {})]
    assert (then["attempts"][0]["steps"][0]["ok"], then["state"], then["frozen_digest"], then["evidence"]) == (None, "open", None, [])
    assert len(then["messages"]) == 2 and len(entry["agents"]) == 2 and entry["state"] == "open"
    assert feed.orchestrator(then) == "waits for 2 agents"
    then, _ = replay.at(d, s, t + timedelta(minutes=1))
    assert feed.orchestrator(then) == "checking Flint's changes"
    then, entry = replay.at(d, s, t + timedelta(minutes=9))
    assert then["state"] == entry["state"] == "closed" and then["attempts"] == d["attempts"] and then["messages"] == d["messages"]
    assert replay.speed(d) == 8 and replay.span(job()) is None


def test_messages_say_who_told_whom_what():
    out = [feed.message(finished(), m).plain.strip() for m in finished()["messages"]]
    at = [f"{datetime.fromisoformat(m['at']).astimezone():%H:%M}  " for m in finished()["messages"]]
    assert out[2:] == [f"{t}{x}" for t, x in zip(at[2:], (
        "Flint → Swarm  changes", "Swarm → Flint  your changes passed the check", "Swarm → Opal  your changes did not pass: too large",
        "Swarm → Jasper  check this", "Jasper → Swarm  changes", "Swarm → you  done, with Jasper's changes"))]
    a = {"kind": "answer", "from": "Flint", "to": "you", "text": "A shop.", "of": [], "good": None, "at": T0}
    assert feed.message(finished(), a).plain.endswith("Flint → you  A shop.")
    d = finished()
    assert feed.given(d, d["attempts"][2]).plain == "from Flint, Opal" and feed.given(d, d["attempts"][0]) is None
    assert feed.reason(d, d["attempts"][1]) == "too large" and feed.reason(d, d["attempts"][0]) == ""


def test_a_message_travels_along_the_lines_to_its_box():
    d = busy_team()
    layout, picture, _ = drawn(busy_world(d), {"j": d}, ALL, size=(170, 200))
    picture.send(layout, "j/Opal", "j/Jasper", GREEN, "notes")
    picture.send(layout, "j", "gone", GREEN, "nothing")
    (f,) = picture.flights
    assert f.way == ["j/Opal", "j", "j/Jasper"]          # they have nothing to do with each other: over the orchestrator
    inside = [(x + 1, y + 1, x + w - 1, y + h - 1) for x, y, w, h in picture.boxes.values()]
    seen = 0
    for _ in range(200):
        rows = ["".join(s.text for s in r) for r in picture.draw(layout)]
        heads = [(row.index("◆"), y) for y, row in enumerate(rows) if "◆" in row and picture.flights]
        assert not any(a <= x < c and b <= y < e for x, y in heads for a, b, c, e in inside)
        seen += len(heads)
        if not picture.step():
            break
    assert seen > 5 and not picture.flights and not picture.arrived          # it came, was shown for a while, and went


def test_the_graph_shows_a_finished_swarm_once_more(swarmd, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.tui.replay.LONGEST_S", 3.0)
    d = finished()
    swarmd.jobs["old"], swarmd.world = d, world(in_world("old", d))

    async def script(app, pilot, type_):
        await type_("/graph", 1.5)
        assert "Swarm → Jasper" in screen(app) and "r replay" in screen(app) and not app.screen.picture.flights        # old messages do not move
        await pilot.press("r")
        await pilot.pause(0.5)
        assert "Replay of the latest round" in screen(app) and "Swarm → Jasper" not in screen(app) and "orchestrator" in screen(app)
        await pilot.press("m")
        await pilot.pause(0.5)
        assert isinstance(app.screen, Talk) and "The orchestrator gives the agents their tasks" in screen(app)
        await pilot.press("escape", "r")
        await pilot.pause(0.5)
        assert "Replay" not in screen(app) and "Swarm → Jasper" in screen(app)
        await pilot.press("r")
        await pilot.pause(7.6)       # it stays at the result for a moment
        assert "Replay" not in screen(app) and "Swarm → you" in screen(app)      # it ends by itself
        assert app.details["old"] == d
    drive(swarmd, tmp_path, script, size=(150, 50))


# ---- /preferences ----

def test_preferences_are_shown_set_and_cleared(swarmd, tmp_path):
    with_team(swarmd, working=False)
    chat = next(iter(swarmd.chats))

    async def script(app, pilot, type_):
        await type_("/preferences")
        assert "There are no preferences yet" in screen(app)
        await type_("/preferences Ask me before adding a package")
        assert swarmd.wishes == {chat: "Ask me before adding a package"} and "For this project, from your next message on" in screen(app)
        await type_("/preferences all Use at most three agents")
        assert swarmd.wishes["all"] == "Use at most three agents" and "For all your projects, from your next message on" in screen(app)
        await type_("/preferences All tests in English")                # only the small word alone means all projects
        assert swarmd.wishes == {chat: "All tests in English", "all": "Use at most three agents"}
        await type_("/preferences")
        assert "This project:" in screen(app) and "All your projects:" in screen(app)
        await type_("/preferences clear")
        await type_("/preferences all clear")
        assert swarmd.wishes == {chat: "", "all": ""} and "Cleared for all your projects" in screen(app)
        await type_("/preferences " + "x" * 12_001)
        assert "at most 12,000 characters" in screen(app)
    drive(swarmd, tmp_path, script)


def test_preferences_set_before_the_first_message_go_with_it(swarmd, tmp_path):
    async def script(app, pilot, type_):
        await type_("/preferences Ask me first")
        await type_("/preferences")
        assert swarmd.wishes == {} and screen(app).count("Ask me first") >= 3
        await type_("Make a shop")
        await type_("And a door")
        first, *more = [b for method, path, b in swarmd.asked if method == "POST" and (path == "/chats" or path.endswith("/messages"))]
        assert first["preferences"] == "Ask me first" and more and all("preferences" not in b for b in more)
    drive(swarmd, tmp_path, script)


# ---- /model ----

def chosen(swarmd) -> list[dict]:
    return [b for method, path, b in swarmd.asked if method == "POST" and path.endswith("/model")]


def test_the_model_of_the_orchestrator_is_picked_step_by_step(swarmd, tmp_path):
    with_team(swarmd, working=False)

    async def script(app, pilot, type_):
        await type_("/model")
        first = screen(app)
        assert "Whose model?" in first and "orchestrator" in first and "Flint" in first and "every Codex agent" in first
        await pilot.press("enter")
        await pilot.pause(0.1)
        second = screen(app)
        assert "Model for orchestrator" in second and "claude-opus-5-6" in second and "your login refused it before" in second and "starts a new conversation" in second
        await pilot.press("down", "down", "enter")
        await pilot.pause(0.1)
        assert "Effort for orchestrator with claude-opus-5-6" in screen(app)
        await pilot.press("escape", "escape")               # back to who, and there again
        await pilot.pause(0.1)
        assert "Whose model?" in screen(app)
        await pilot.press("enter", "down", "down", "enter", "down", "down", "enter")
        await pilot.pause(0.3)
        assert chosen(swarmd) == [{"who": "orchestrator", "model": "claude/claude-opus-5-6", "effort": "high"}]
        assert "claude-opus-5-6, high effort, from the next turn on" in screen(app)
        await type_("/model orchestrator")
        assert "● claude-opus-5-6" in screen(app)
        await pilot.press("up", "up", "enter")
        await pilot.pause(0.3)
        assert chosen(swarmd)[-1] == {"who": "orchestrator", "model": None}
    drive(swarmd, tmp_path, script)


def test_a_model_is_chosen_in_one_line(swarmd, tmp_path):
    with_team(swarmd, working=False)

    async def script(app, pilot, type_):
        await type_("/model flint opus high")
        await type_("/model codex auto")
        assert chosen(swarmd) == [{"who": "f", "model": "opus", "effort": "high"}, {"who": "codex", "model": None, "effort": ""}]
        assert "Flint: opus, high effort" in screen(app)
        await type_("/model orchestrator nope")
        assert "there is no model 'nope'" in screen(app)
        await type_("/model zed opus")
        assert "Say whose model" in screen(app)
    drive(swarmd, tmp_path, script)


def test_a_model_chosen_before_the_first_message_goes_with_it(swarmd, tmp_path):
    async def script(app, pilot, type_):
        await type_("/model orchestrator claude/claude-opus-5-6 low")
        await type_("Make a shop")
        [sent] = [b for method, path, b in swarmd.asked if (method, path) == ("POST", "/chats")]
        assert sent["picks"] == [{"who": "orchestrator", "model": "claude/claude-opus-5-6", "effort": "low"}]
    drive(swarmd, tmp_path, script)


def test_m_in_the_agents_view_picks_the_model_of_the_agent_that_is_shown(swarmd, tmp_path):
    swarmd.chats["s-chess"] = with_team(swarmd, working=False)

    async def script(app, pilot, type_):
        await type_("/agents")
        app.agent = "f"
        await pilot.press("m")
        await pilot.pause(0.3)
        assert "Model for Flint" in screen(app), screen(app)
        await pilot.press("down", "enter", "enter")
        await pilot.pause(0.2)
        assert chosen(swarmd) == [{"who": "f", "model": "claude/claude-sonnet-5-5", "effort": ""}]
        assert "Flint: claude-sonnet-5-5" in screen(app)
    drive(swarmd, tmp_path, script)


def test_a_refused_model_is_explained(swarmd, tmp_path):
    d = job(attempts=[agent("Orchestrator", "lost", role="route", id="r1", agent_id="o", ended_by="model_refused", told={"model": "claude-x"})])
    swarmd.next = d | {"state": "closed", "outcome": "no_candidate", "reason": "model_refused"}

    async def script(app, pilot, type_):
        await type_("Make a shop")
        assert "may not use claude-x" in screen(app) and "/model" in screen(app)
    drive(swarmd, tmp_path, script)


def test_the_readme_lists_every_command():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    table = readme.split("### Commands in the terminal app")[1].split("\n### ")[0]
    first = " ".join(line.split("|")[1] for line in table.splitlines() if line.startswith("|"))
    assert set(re.findall(r"`/([a-z]+)`", first)) == set(COMMANDS)


@pytest.mark.parametrize("view", [Agents, Graph, Panel])
@pytest.mark.parametrize("late", ["load_world", "load_swarm", "load_agent"])
def test_a_view_that_is_left_while_it_waits_for_an_answer(swarmd, tmp_path, monkeypatch, view, late):
    """Its boxes are gone then, and asking for one ended the whole app."""
    with_team(swarmd)
    real, left = getattr(SwarmApp, late), []

    async def slow(self, *a, **k):
        await real(self, *a, **k)
        if left:                                # the answer comes just when its boxes are gone, and before its end
            while left[0].query("*"):
                await asyncio.sleep(0)
    monkeypatch.setattr(SwarmApp, late, slow)

    async def script(app, pilot, type_):
        await pilot.press("tab", *{Agents: [], Graph: ["tab"], Panel: ["enter"]}[view])
        await pilot.pause(0.3)
        assert isinstance(app.screen, view)
        left.append(app.screen)
        app.screen.wake.set()
        await pilot.pause(0.1)
        app.show("chat")
        await pilot.pause(0.5)
        assert app.is_running and app._exception is None
    app_drive(swarmd, tmp_path, script)


def test_an_agent_that_broke_off_is_not_said_to_have_finished():
    """Its budget or the provider ended it: the CLI came back with an error, and there is nothing to show."""
    a = {"role": "work", "state": "succeeded", "patch_digest": None, "ended_by": "completed"}
    assert feed.verdict({}, a | {"cli_ok": False}) == ("broke off, no changes", feed.AMBER)
    assert feed.verdict({}, a | {"cli_ok": True})[0] == feed.verdict({}, a)[0] == "finished, no changes"


def test_who_goes_on_from_a_result_that_a_hidden_test_refused_repairs_it():
    """The project's own tests passed first, and then the hidden one failed: the last word counts."""
    seen = [{"digest": d, "stage": "screen", "verdict": v, "stages": {}} for d in ("d1", "d2") for v in ("pass", "rejected:proof")]
    flint, merge = agent("Flint", "succeeded", patch_digest="d1"), agent("Put together", "succeeded", kind="merge", role="merge", source=None, patch_digest="d2")
    says = lambda *a: words(feed.swarm(job(attempts=a, evidence=seen)))  # noqa: E731
    again = says(flint, agent("Flint", parent_digest="d1", wave=2))
    assert "repairs its result" in again and "checks" not in again
    assert "repairs the joined result" in says(flint, merge, agent("Opal", parent_digest="d2", wave=3))
    assert "repairs Flint's result" in says(flint, agent("Opal", parent_digest="d1", wave=2))


def test_work_beside_the_keys_that_meets_a_closed_app_is_no_error():
    import asyncio
    from types import SimpleNamespace

    from swarm.tui.app import while_open

    @while_open
    async def late(self):
        self.screen_stack[0]
    asyncio.run(late(SimpleNamespace(is_running=False, screen_stack=[])))
    with pytest.raises(IndexError):
        asyncio.run(late(SimpleNamespace(is_running=True, screen_stack=[])))
