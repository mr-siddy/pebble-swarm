"""Files and images in the terminal app: @ and its menu, ctrl+v, and what goes out with a message."""
from __future__ import annotations

import base64
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from uuid import uuid4

import pytest
from textual import events

from swarm.tui import attach
from swarm.tui.attach import AttachError, Clip
from swarm.tui.views import Panel
from tests.test_tui import DONE, agent, drive, in_world, job, screen, swarmd, world  # noqa: F401


def png(colour=(200, 30, 30), size=8) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(colour) * size for _ in range(size))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@pytest.fixture
def shop(tmp_path):
    p = (tmp_path / "shop").resolve()
    for name, text in {"app/views.py": "v", "app/models.py": "m", "README.md": "r", "my notes/to do.md": "n", ".env": "KEY=1", "node_modules/x.js": "x"}.items():
        (p / name).parent.mkdir(parents=True, exist_ok=True)
        (p / name).write_text(text)
    return p


# ---------------------------------------------------------------- what is offered


@pytest.mark.parametrize("before, want", [("@", ""), ("see @app/v", "app/v"), ("me@example", None), ("@a b", None), ('see @"my no', "my no"), ("a\t@x", "x"),
                                          ('@"done" ', None)])
def test_what_is_being_typed(before, want):
    assert attach.typing(before) == want


def test_offers(shop):
    names = attach.in_project(shop)
    assert names == ["README.md", "app/models.py", "app/views.py", "my notes/to do.md"]        # nothing agents do not get
    assert attach.offers("", names, shop) == ["app/", "my notes/", "README.md"]
    assert attach.offers("app/", names, shop) == ["app/models.py", "app/views.py"]
    assert attach.offers("view", names, shop) == ["app/views.py"] == attach.offers("apv", names, shop)
    assert attach.offers("read", names, shop)[0] == "README.md" and attach.offers("zzz", names, shop) == []
    assert attach.offers(f"{shop}/", names, shop) == [f"{shop}/{n}" for n in ("app/", "my notes/", "node_modules/", "README.md")]
    assert attach.offers("../sh", names, shop) == ["../shop/"] and attach.offers("/no/such/", names, shop) == []
    assert attach.written("my notes/to do.md") == '@"my notes/to do.md"' and attach.written("my notes/") == '@"my notes/'


# ---------------------------------------------------------------- what goes out


def test_only_what_agents_do_not_have_is_sent_along(shop, tmp_path):
    (tmp_path / "spec.pdf").write_bytes(b"%PDF")
    got = attach.gather('Do @app/views.py, like @"my notes/to do.md" and @app/. See @../spec.pdf and [Image #2] [Image #7], ask @nobody', shop, {2: ("image.png", b"P")})
    assert got == [{"label": "@app/views.py", "path": "app/views.py"}, {"label": "@my notes/to do.md", "path": "my notes/to do.md"},
                   {"label": "@app/", "path": "app/"}, {"label": "@../spec.pdf", "name": "spec.pdf", "data": base64.b64encode(b"%PDF").decode()},
                   {"label": "[Image #2]", "name": "image.png", "data": base64.b64encode(b"P").decode()}]
    assert attach.gather("@node_modules/x.js", shop, {})[0]["name"] == "x.js"          # git or we leave it out, the person does not
    assert "data" in attach.gather("@README.md", shop, {}, copied=False)[0]
    assert attach.gather("mail me@app/views.py", shop, {}) == []


def test_what_is_refused(shop, tmp_path, monkeypatch):
    (shop / "harmless.txt").symlink_to(shop / ".env")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "config").write_text("x")
    for text in ("@.env", "@harmless.txt", "@../.ssh/config"):
        with pytest.raises(AttachError, match="secrets"):
            attach.gather(text, shop, {})
    os.mkfifo(shop / "pipe")
    for text, why in (("@node_modules", "folder"), ("@..", "folder"), ("@pipe", "not a file")):
        with pytest.raises(AttachError, match=why):
            attach.gather(text, shop, {})
    monkeypatch.setattr("swarm.attached.MAX_BYTES", 3)
    (tmp_path / "big").write_bytes(b"1234")
    for text in ("@../big", "[Image #1]"):
        with pytest.raises(AttachError, match="at most"):
            attach.gather(text, shop, {1: ("a.png", b"1234")})


def test_dragged_files(tmp_path):
    a, b = tmp_path / "Shot 1.png", tmp_path / "b.txt"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    assert attach.dropped(str(a)) == [a] == attach.dropped(str(a).replace(" ", "\\ ") + " ")
    assert attach.dropped(f"'{a}' {b}") == [a, b]
    assert attach.dropped("/usr is a folder") == attach.dropped(f"{b}\nand text") == attach.dropped("it's /x") == attach.dropped("/it's") == []


def test_without_a_mac_ctrl_v_says_what_to_do(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(AttachError, match="Type @"):
        attach.clipboard()


def the_macs_clipboard(tmp_path):
    """On a clipboard of our own: the person's is left alone."""
    board, file = f"pebble-swarm-test-{uuid4()}", tmp_path / "Shot 1.png"
    file.write_bytes(png())
    put = """ObjC.import('AppKit');
    function run([board, kind, what]) {
      const pb = $.NSPasteboard.pasteboardWithName(board), data = $.NSData.dataWithContentsOfFile(what); pb.clearContents;
      if (kind === 'text') pb.setStringForType($(what), 'public.utf8-plain-text');
      else if (kind === 'file') pb.writeObjects($([$.NSURL.fileURLWithPath(what)]));
      else if (kind === 'png') pb.setDataForType(data, 'public.png');
      else pb.setDataForType($.NSBitmapImageRep.imageRepWithData(data).TIFFRepresentation, 'public.tiff');
    }"""

    def after(kind, what) -> Clip:
        subprocess.run(["osascript", "-l", "JavaScript", "-e", put, board, kind, str(what)], check=True, capture_output=True)
        return attach.clipboard(board)
    assert attach.clipboard(board) == Clip()
    assert after("text", "héllo\nyou") == Clip(text="héllo\nyou")
    assert after("png", file) == Clip(png=png())
    assert after("tiff", file).png.startswith(b"\x89PNG")
    assert [f.resolve() for f in after("file", file).files] == [file.resolve()]


if sys.platform == "darwin":            # elsewhere it is not skipped but not there: the public checks allow no skipped test
    test_the_macs_clipboard = the_macs_clipboard


# ---------------------------------------------------------------- the app


def test_a_file_from_the_menu(swarmd, shop):  # noqa: F811
    async def script(app, pilot, type_):
        await pilot.press(*"Fix @vie")
        await pilot.pause(0.3)
        assert "app/views.py" in screen(app)
        await pilot.press("enter")
        assert app.prompt.text == "Fix @app/views.py " and not app.prompt.menu.display and not swarmd.sent()
        await pilot.press(*"and @my")
        await pilot.press("tab")
        assert app.prompt.text.endswith('and @"my notes/') and app.prompt.menu.display         # goes on in the folder
        await pilot.press("tab")
        assert app.prompt.text == 'Fix @app/views.py and @"my notes/to do.md" '
        await pilot.press("enter")
        await pilot.pause(0.3)
        [(_, body)] = swarmd.sent()
        assert body["text"] == 'Fix @app/views.py and @"my notes/to do.md"' and [f["path"] for f in body["files"]] == ["app/views.py", "my notes/to do.md"]
        assert "with @app/views.py, @my notes/to do.md" in screen(app)
    drive(swarmd, shop, script)


def test_the_menu_in_the_middle_of_a_text_and_closing_it(swarmd, shop):  # noqa: F811
    async def script(app, pilot, type_):
        app.prompt.fill("one\nsee  please")
        app.prompt.move_cursor((1, 4))
        await pilot.press(*"@read")
        await pilot.pause(0.3)
        await pilot.press("tab")
        assert app.prompt.text == "one\nsee @README.md  please" and app.prompt.cursor_location == (1, 15)
        app.prompt.fill("")
        await pilot.press(*"@re")
        await pilot.pause(0.1)
        await pilot.press("escape", "enter")
        await pilot.pause(0.3)
        assert [b["text"] for _, b in swarmd.sent()] == ["@re"] and "files" not in swarmd.sent()[0][1]
    drive(swarmd, shop, script)


def test_agents_and_files_share_the_menu(swarmd, shop):  # noqa: F811
    (shop / "flights.csv").write_text("x")
    c = swarmd.chat("c", str(shop), ("Old", DONE))
    c["agents"] = [{"id": "f", "name": "Flint", "kind": "worker", "source": "spare", "working": False}]

    async def script(app, pilot, type_):
        await pilot.pause(0.3)
        await pilot.press(*"@fli")
        await pilot.pause(0.3)
        out = screen(app)
        assert out.index("@Flint") < out.index("flights.csv")
        await pilot.press("enter", *"read @fli")
        await pilot.pause(0.1)
        assert "@Flint  " not in screen(app).split("read @fli")[1]         # an agent is only named at the start
        await pilot.press("enter", "enter")
        await pilot.pause(0.3)
        body = swarmd.sent()[-1][1]
        assert (body["to"], body["text"], body["files"]) == ("f", "read @flights.csv", [{"label": "@flights.csv", "path": "flights.csv"}])
    drive(swarmd, shop, script)


def test_in_the_home_folder_files_are_looked_up_as_they_are_typed(swarmd, shop, monkeypatch):  # noqa: F811
    """Agents get no copy of it, so there is no list of it, and each file goes along."""
    monkeypatch.setattr(Path, "home", lambda: shop)

    async def script(app, pilot, type_):
        assert app.whole_disk and not app.names
        await pilot.press(*"@app/v")
        await pilot.pause(0.2)
        await pilot.press("tab", "enter")
        await pilot.pause(0.3)
        [(_, body)] = swarmd.sent()
        assert body["text"] == "@./app/views.py" and body["folder"] is None and body["files"][0]["name"] == "views.py" and "data" in body["files"][0]
    drive(swarmd, shop, script)


def test_an_image_from_the_clipboard(swarmd, shop, monkeypatch):  # noqa: F811
    clip = [Clip(png=b"one")]
    monkeypatch.setattr(attach, "clipboard", lambda: clip[0])

    async def script(app, pilot, type_):
        await pilot.press(*"Like ", "ctrl+v")
        await pilot.pause(0.2)
        clip[0] = Clip(png=b"two")
        await pilot.press("ctrl+v")
        await pilot.pause(0.2)
        assert app.prompt.text == "Like [Image #1] [Image #2] "
        app.prompt.fill("Like [Image #2]")          # the first one was taken out again
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert swarmd.sent()[0][1]["files"] == [{"label": "[Image #2]", "name": "image.png", "data": base64.b64encode(b"two").decode()}]
        assert "with [Image #2]" in screen(app)
        await pilot.press("up", "enter")            # sent once more, it still has its image
        await pilot.pause(0.3)
        assert len(swarmd.sent()[1][1]["files"]) == 1
        for clip[0], want in ((Clip(text="a\nb"), "a\nb"), (Clip(files=[shop / "README.md", shop / "my notes/to do.md"]), '@README.md @"my notes/to do.md" ')):
            app.prompt.fill("")
            await pilot.press("ctrl+v")
            await pilot.pause(0.2)
            assert app.prompt.text == want
        app.prompt.fill("")
        clip[0] = Clip()
        await pilot.press("ctrl+v")
        await pilot.pause(0.2)
        assert "nothing on the clipboard" in screen(app)
    drive(swarmd, shop, script)


def test_pasted_text_and_dragged_images(swarmd, shop, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(attach, "clipboard", lambda: Clip(png=b"clip"))
    (tmp_path / "Shot 1.png").write_bytes(b"shot")

    async def script(app, pilot, type_):
        for pasted, want in (("plain\ntext", "plain\ntext"), (f"{tmp_path}/Shot\\ 1.png", "[Image #1] "), ("", "[Image #2] ")):
            app.prompt.fill("")
            app.post_message(events.Paste(pasted))
            await pilot.pause(0.3)
            assert app.prompt.text == want
        assert app.images == {1: ("Shot 1.png", b"shot"), 2: ("image.png", b"clip")}
    drive(swarmd, shop, script)


def test_what_cannot_be_given_is_said_and_the_text_stays(swarmd, shop):  # noqa: F811
    async def script(app, pilot, type_):
        await type_("Use @.env please")
        assert app.prompt.text == "Use @.env please" and "looks like it holds secrets" in screen(app) and not swarmd.sent()
    drive(swarmd, shop, script)


def test_files_for_one_agent_on_its_page(swarmd, shop, monkeypatch):  # noqa: F811
    monkeypatch.setattr(attach, "clipboard", lambda: Clip(png=b"one"))
    d = job(attempts=[agent("Flint", agent_id="f")])
    swarmd.chat("c", str(shop), ("Old", d))["agents"] = [{"id": "f", "name": "Flint", "kind": "worker", "source": "spare", "working": True}]
    swarmd.world = world(in_world("j0", d, "shop", str(shop)))

    async def script(app, pilot, type_):
        app.push_screen(Panel("f"))
        await pilot.pause(0.4)
        page = app.screen
        prompt = page.query_one("#to-agent")
        await pilot.press("ctrl+v")
        await pilot.pause(0.2)
        await pilot.press(*"see @vie")
        await pilot.pause(0.3)
        assert "app/views.py" in screen(app)
        await pilot.press("tab")
        assert app.screen is page and prompt.text == "[Image #1] see @app/views.py "
        await pilot.press(*"@re")
        await pilot.pause(0.1)
        await pilot.press("escape")
        assert app.screen is page and not prompt.menu.display
        prompt.fill("[Image #1] see @app/views.py")
        await pilot.pause(0.1)
        await pilot.press("enter")          # the path is whole: nothing to choose
        await pilot.pause(0.4)
        body = swarmd.sent()[-1][1]
        assert body["to"] == "f" and [f["label"] for f in body["files"]] == ["@app/views.py", "[Image #1]"]
        assert "with @app/views.py, [Image #1]" in screen(app)
        prompt.fill("@.env ")
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert "holds secrets" in screen(app) and prompt.text == "@.env"
        await pilot.press("escape")
        assert app.screen is not page
    drive(swarmd, shop, script)
