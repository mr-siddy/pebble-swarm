"""The column on the right of the terminal app: the messages beside the chat, and the files on an agent's page."""
from __future__ import annotations

import httpx
import pytest
from textual.containers import VerticalScroll

from swarm.tui.side import Board, Files, Rows, changed, marks
from swarm.tui.terminal import Terminal
from swarm.tui.views import Panel
from tests.test_tui import DONE, PATCH, T0, agent, drive, job, person, screen, soon, step, swarmd  # noqa: F401 - swarmd is a fixture

NEW = b"diff --git a/b.py b/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/b.py\n@@ -0,0 +1,2 @@\n+one\n+two\n"
GONE = b"diff --git a/old.py b/old.py\ndeleted file mode 100644\n--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
LONG = "Which fields does an invoice have? " * 20 + "END"


def says(n, kind="say", a="Flint", b="Opal", text="Hello", of=()) -> dict:
    return {"id": f"{kind}/{a}/{b}/{n}", "at": f"2026-12-27T10:00:{n:02d}+00:00", "kind": kind, "from": a, "to": b, "text": text, "of": list(of), "good": None}


def talks(*said, **over) -> dict:
    return job(attempts=[agent(steps=[step("run", "ls", None)]), agent("Opal", steps=[step("read", "a.py")])], messages=list(said), **over)


# ---------------------------------------------------------------- messages


def test_the_messages_open_beside_the_chat_and_are_live(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = talks(says(1, "ask", "you", None, "Make it"), says(2, text=LONG))
        await type_("Make it")
        assert "ctrl+t messages 2 new" in screen(app) and not app.board.display
        await pilot.press("ctrl+t")
        await pilot.pause(0.2)
        out = screen(app)
        assert "Messages  2" in out and "Flint → Opal" in out and "END" in out and "ctrl+t closes messages" in out and "new" not in out.splitlines()[-1]
        assert "Running ls" in out                                  # the chat is still there
        swarmd.jobs["j0"]["messages"].append(says(3, "say", "Opal", "Flint", "Number and total"))
        await soon(pilot, lambda: "Number and total" in screen(app))
        assert "Messages  3" in screen(app)
        await pilot.press("ctrl+t")
        await pilot.pause(0.1)
        assert not app.board.display and "Messages" not in screen(app)
    drive(swarmd, tmp_path, script, size=(140, 40))


def test_esc_closes_the_messages_first_and_then_stops_the_swarm(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = talks(says(1))
        await type_("Make it")
        await pilot.press("ctrl+t", "escape")
        await pilot.pause(0.2)
        assert not app.board.display and not swarmd.did("POST", "/cancel") and "esc to stop" in screen(app)
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert swarmd.did("POST", "/cancel") == 1
    drive(swarmd, tmp_path, script, size=(140, 40))


def test_a_message_can_be_written_while_the_messages_are_open(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = talks(says(1))
        await type_("Make it")
        await pilot.press("ctrl+t", *"hi", "enter")
        await pilot.pause(0.2)
        assert [b["text"] for _, b in swarmd.sent()] == ["Make it", "hi"] and app.board.display
    drive(swarmd, tmp_path, script, size=(140, 40))


def test_a_reader_who_scrolled_up_in_the_messages_is_left_alone(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = talks(*(says(n, text=f"number {n}") for n in range(1, 30)))
        await type_("Make it")
        await pilot.press("ctrl+t")
        await pilot.pause(0.3)
        box = app.board.query_one(VerticalScroll)
        assert "number 29" in screen(app) and box.scroll_y == box.max_scroll_y > 0
        await pilot.press("pageup")
        await pilot.pause(0.2)
        at = box.scroll_y
        swarmd.jobs["j0"]["messages"].append(says(30, text="number 30"))
        await soon(pilot, lambda: "Messages  30" in screen(app))
        assert box.scroll_y == at < box.max_scroll_y
        await pilot.press("pagedown", "pagedown", "pagedown")
        await pilot.pause(0.2)
        swarmd.jobs["j0"]["messages"].append(says(31, text="number 31"))
        await soon(pilot, lambda: "number 31" in screen(app))
    drive(swarmd, tmp_path, script, size=(140, 40))


def test_in_a_narrow_window_the_messages_cover_the_chat(swarmd, tmp_path):
    async def script(app, pilot, type_):
        swarmd.next = talks(says(1))
        await type_("Make it")
        await soon(pilot, lambda: "ctrl+t messages 1 new" in screen(app))
        await pilot.press("ctrl+t")
        await pilot.pause(0.2)
        assert app.board.size.width > 70 and "Running ls" not in screen(app) and "Flint → Opal" in screen(app)
        await pilot.press("ctrl+t")
        await pilot.pause(0.2)
        assert "Running ls" in screen(app)
    drive(swarmd, tmp_path, script, size=(80, 40))


def test_what_was_said_before_the_app_opened_is_not_new(swarmd, tmp_path):
    swarmd.chat("c", str(tmp_path.resolve()), ("Set x", DONE | {"messages": [says(1)]}))

    async def script(app, pilot, type_):
        assert "ctrl+t messages ·" in screen(app)
        await pilot.press("ctrl+t")
        await pilot.pause(0.2)
        assert "Hello" in screen(app)
        await type_("/new")
        await pilot.pause(0.2)
        assert "Nothing was said yet" in screen(app) and "Hello" not in screen(app)
    drive(swarmd, tmp_path, script, size=(140, 40))


def test_an_earlier_agent_that_hands_over_has_its_name_there(swarmd, tmp_path):
    c = swarmd.chat("c", str(tmp_path.resolve()), ("Set x", talks(says(1, "handover", "idC", "Opal", "the book"))))
    c["agents"] = [{"id": "idC", "name": "Cobalt", "kind": "worker", "source": "claude", "working": False}]

    async def script(app, pilot, type_):
        await pilot.press("ctrl+t")
        await soon(pilot, lambda: "Cobalt → Opal" in screen(app))
        assert "handed over: the book" in screen(app)
    drive(swarmd, tmp_path, script, size=(140, 40))


def test_a_click_opens_and_closes_the_messages(swarmd, tmp_path):
    async def script(app, pilot, type_):
        foot = app.query_one("#foot")
        at = screen(app).splitlines()[foot.region.y].index("messages")
        await pilot.click(offset=(at, foot.region.y))
        await pilot.pause(0.2)
        assert app.board.display
        await pilot.click(".side-close")
        await pilot.pause(0.2)
        assert not app.board.display
    drive(swarmd, tmp_path, script, size=(140, 40))


# ---------------------------------------------------------------- which lines and files were changed


def test_the_changed_lines_of_a_diff():
    assert marks(PATCH.decode()) == {1, 2} and marks("") == set()
    assert marks("--- a/x\n+++ b/x\n@@ -3,2 +4,3 @@ def f():\n a\n+b\n c\n@@ -9 +11 @@\n-x\n+y\n\\ No newline at end of file\n") == {5, 11}


def test_files_that_an_agent_only_took_over_are_not_its_own():
    assert [(f["path"], f["plus"], f["minus"], f["gone"]) for f in changed(PATCH + NEW + GONE)] == [("a.py", 2, 1, False), ("b.py", 2, 0, False), ("old.py", 0, 1, True)]
    assert [f["path"] for f in changed(PATCH + NEW, PATCH)] == ["b.py"]
    assert changed(b"") == []


# ---------------------------------------------------------------- files


class Page:
    """An agent's page, with what swarmd says of its files."""

    def __init__(self, swarmd, monkeypatch, **turn) -> None:
        for name in ("LOOK_S", "LIVE_S"):
            monkeypatch.setattr(f"swarm.tui.views.{name}", 0.05)
        monkeypatch.setattr("swarm.tui.side.FRESH_S", 0.05)
        self.swarmd, self.patches, self.contents, self.asked = swarmd, {"d1": PATCH + NEW + GONE}, {"a.py": "x = 2\ny = 3\n", "b.py": "one\ntwo\n"}, []
        self.live, self.status = {"files": [], "more": 0}, 200
        a = agent(**turn)
        swarmd.people["f"] = person(job(attempts=[a]), a) | {"id": "f"}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        path, want = r.url.path, r.url.params.get("path")
        if path == "/agents/f/files":
            self.asked.append(want)
            file = {"path": want, "text": self.contents[want], "diff": PATCH.decode() if want == "a.py" else "", "problem": ""} if want else None
            return httpx.Response(self.status, json=self.live | {"file": file} if self.status == 200 else {"detail": "no"})
        if path.endswith("/file"):
            return httpx.Response(200, text=self.contents[want])
        if "/patches/" in path:
            return httpx.Response(200, content=self.patches[path.rpartition("/")[2]])
        return self.swarmd(r)


FINISHED = {"state": "succeeded", "patch_digest": "d1"}


def test_the_files_of_an_agent_that_has_finished(swarmd, tmp_path, monkeypatch):
    page = Page(swarmd, monkeypatch, **FINISHED)

    async def script(app, pilot, type_):
        app.push_screen(Panel("f"))
        await soon(pilot, lambda: "ctrl+t files 3" in screen(app))
        await pilot.press("ctrl+t")
        await soon(pilot, lambda: "a.py  +2 −1" in screen(app))
        out = screen(app)
        assert "Files  3 changed" in out and "as Flint left them" in out and "old.py  deleted" in out and "ctrl+t closes files" in out
        await pilot.press("enter")
        await soon(pilot, lambda: "y = 3" in screen(app))
        assert "← a.py  +2 −1" in screen(app) and "❱ 1" in screen(app)          # changed lines are marked
        await pilot.press("left")
        await soon(pilot, lambda: "Files  3 changed" in screen(app))
        await pilot.press("down", "enter")
        await soon(pilot, lambda: "two" in screen(app))
        assert "❱" not in screen(app).split("b.py", 1)[1].split("ctrl+t")[0].replace("❯", "")            # all of it is new
        await pilot.press("left", "down", "enter")
        await soon(pilot, lambda: "This file was deleted" in screen(app))
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert isinstance(app.screen, Panel) and not app.screen.files.display
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, Panel)
    drive(page, tmp_path, script, size=(150, 40))


def test_a_long_file_opens_at_its_first_change(swarmd, tmp_path, monkeypatch):
    page = Page(swarmd, monkeypatch, **FINISHED)
    page.contents["a.py"] = "\n".join("changed here" if n == 200 else f"line {n} " + "x" * (n % 7 * 20) for n in range(1, 401))
    page.patches["d1"] = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -200 +200 @@\n-x\n+changed here\n"

    async def script(app, pilot, type_):
        app.push_screen(Panel("f", files=True))
        await soon(pilot, lambda: "a.py  +1 −1" in screen(app))
        await pilot.press("enter")
        await soon(pilot, lambda: "changed here" in screen(app))
        assert "❱ 200" in screen(app)
    drive(page, tmp_path, script, size=(150, 40))


def test_the_files_of_an_agent_at_work_are_live(swarmd, tmp_path, monkeypatch):
    page = Page(swarmd, monkeypatch)

    async def script(app, pilot, type_):
        app.push_screen(Panel("f"))
        await pilot.pause(0.3)
        assert page.asked == [] and "ctrl+t files ·" in screen(app)             # nobody looks: nothing is asked
        await pilot.press("ctrl+t")
        await soon(pilot, lambda: "Flint has changed no files yet" in screen(app))
        page.live = {"files": [{"path": "a.py", "plus": 2, "minus": 1, "gone": False}], "more": 0}
        await soon(pilot, lambda: "a.py  +2 −1" in screen(app))
        assert "as they are now, while Flint works" in screen(app)
        await pilot.press("enter")
        await soon(pilot, lambda: "y = 3" in screen(app))
        page.contents["a.py"] = "x = 2\ny = 4\n"
        await soon(pilot, lambda: "y = 4" in screen(app))
        page.status = 409
        await soon(pilot, lambda: "cannot be read at the moment" in screen(app))
        assert "y = 4" in screen(app)                                           # what was read stays
        a = agent(**FINISHED)
        page.contents["a.py"] = "x = 2\ny = 3\n"
        swarmd.people["f"] = person(job(attempts=[a]), a) | {"id": "f"}
        await soon(pilot, lambda: "as Flint left it" in screen(app) and "y = 3" in screen(app))
    drive(page, tmp_path, script, size=(150, 40))


def test_keys_go_to_the_line_while_something_is_written(swarmd, tmp_path, monkeypatch):
    page = Page(swarmd, monkeypatch, **FINISHED)

    async def script(app, pilot, type_):
        app.push_screen(Panel("f", files=True))
        await soon(pilot, lambda: "a.py  +2 −1" in screen(app))
        await pilot.press(*"hi", "enter")
        await pilot.pause(0.2)
        assert app.screen.files.opened is None and app.screen.sent and app.screen.sent[-1]["text"] == "hi"
    swarmd.chats["c"] = swarmd.chat("c", None)
    drive(page, tmp_path, script, size=(150, 40))


def test_f_opens_the_files_from_the_list_of_agents_and_a_click_opens_one(swarmd, tmp_path, monkeypatch):
    from tests.test_tui import in_world, world
    page = Page(swarmd, monkeypatch, **FINISHED)
    d = job(attempts=[agent(agent_id="f", **FINISHED)])
    swarmd.jobs["new"], swarmd.world = d, world(in_world("new", d))

    async def script(app, pilot, type_):
        await type_("/agents")
        await pilot.press("f")
        await soon(pilot, lambda: isinstance(app.screen, Panel) and "a.py  +2 −1" in screen(app))
        await pilot.click(Rows, offset=(3, 1))
        await soon(pilot, lambda: "two" in screen(app) and "← b.py" in screen(app))
    drive(page, tmp_path, script, size=(150, 40))


@pytest.mark.parametrize("size", [(60, 24), (100, 30), (200, 50)])
def test_it_fits_every_window(swarmd, tmp_path, monkeypatch, size):
    page = Page(swarmd, monkeypatch, **FINISHED)

    async def script(app, pilot, type_):
        app.push_screen(Panel("f", files=True))
        await soon(pilot, lambda: "a.py  +2 −1" in screen(app))
        side, left = app.screen.query_one(Files), app.screen.query_one(Terminal)
        assert side.region.right <= size[0] and (left.size.width >= 40 or size[0] < 100)
        assert "esc closes" in screen(app)
    drive(page, tmp_path, script, size=size)
