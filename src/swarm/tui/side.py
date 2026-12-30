"""The column on the right that opens and closes: in the chat what the agents say to each other, on an agent's page the files
it changed. The keys stay with the line a person writes in; `Side.key` gets those that are meant for the column."""
from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

from rich.console import Group
from rich.padding import Padding
from rich.syntax import Syntax
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from swarm.tui import feed, patches
from swarm.tui.client import ApiError
from swarm.tui.terminal import stay_at_end
from swarm.tui.theme import AMBER, GREEN, MUTED, PANEL, RED

if TYPE_CHECKING:
    from swarm.tui.client import Client

NARROW = 100                # columns; below, the open column covers what is beside it
FRESH_S = 2.0               # between two looks into a container
LINES = 5_000               # of a file; a longer one is cut
KEY = "ctrl+t"


def link(words: str, action: str, look: str = "") -> Text:
    """Words that do something when they are clicked."""
    out = Text(words, look)
    out.apply_meta({"@click": action})
    return out


class Split(Horizontal):
    """What is always there, and a Side next to it."""

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < NARROW, "narrow")


class Side(Vertical):
    def __init__(self, open_: bool = False) -> None:
        super().__init__()
        self.display = open_

    def compose(self) -> ComposeResult:
        with Horizontal(classes="side-head"):
            yield Static(classes="side-title", markup=False)
            yield Static("×", classes="side-close", markup=False)
        yield from self.body()
        yield Static(classes="side-keys", markup=False)

    def body(self) -> ComposeResult:
        raise NotImplementedError

    def on_mount(self) -> None:
        if self.parent:
            self.parent.set_class(self.display, "open")

    def toggle(self) -> None:
        self.display = not self.display
        if self.parent:
            self.parent.set_class(self.display, "open")

    @on(events.Click, ".side-close")
    def close(self) -> None:
        self.screen.action_side() if hasattr(self.screen, "action_side") else self.app.action_side()        # type: ignore[attr-defined]

    def tell(self, title: Text, keys: str) -> None:
        self.query_one(".side-title", Static).update(title)
        self.query_one(".side-keys", Static).update(Text(keys, MUTED, no_wrap=True, overflow="ellipsis"))

    def key(self, key: str) -> bool:
        """Whether it used the key. Only asked while it is open."""
        return False


def _scroll(box: VerticalScroll, key: str) -> bool:
    go = {"up": box.scroll_up, "down": box.scroll_down, "pageup": box.scroll_page_up, "pagedown": box.scroll_page_down, "home": box.scroll_home, "end": box.scroll_end}
    # at the end it stays: Textual would let go of it, and new lines would not be followed any more
    if key in go and not (key in ("down", "pagedown", "end") and box.scroll_y >= box.max_scroll_y):
        go[key](animate=False)
    return key in go


# ---------------------------------------------------------------- messages


class Board(Side):
    """Who told whom what in this conversation, as it is said."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: set[str] = set()                         # while it was open, or before the app was
        self.views: dict[str, tuple[Static, str]] = {}

    def body(self) -> ComposeResult:
        yield VerticalScroll(can_focus=False)

    def news(self, said: list[tuple[str, dict, dict]]) -> int:
        return sum(key not in self.seen for key, _, _ in said)

    def show(self, said: list[tuple[str, dict, dict]]) -> None:
        """Each message with its key and the round it was said in."""
        box = self.query_one(VerticalScroll)
        self.tell(Text.assemble(("Messages", "bold"), (f"  {len(said)}" if said else "", MUTED)), "pgup pgdn scroll · esc closes")
        self.seen.update(key for key, _, _ in said)
        said = said or [("", {}, {})]
        first = not self.views
        if list(self.views) != [key for key, _, _ in said[:len(self.views)]]:       # one came in between, or it is another conversation
            box.remove_children()
            self.views = {}
        if not first:
            stay_at_end(box)
        fresh = []
        for key, d, m in said:
            view, made = self.views.get(key, (None, ""))
            if made == (now := f"{m} {feed.names(d)}"):
                continue
            drawn = self.line(d, m) if m else Text("Nothing was said yet. What the agents, the orchestrator and you tell each other appears here.", MUTED)
            if view is None:
                view = Static(drawn, markup=False)
                fresh.append(view)
            else:
                view.update(drawn)
            self.views[key] = view, now
        if fresh:
            box.mount_all(fresh)
        if first:
            self.call_after_refresh(box.anchor)

    @staticmethod
    def line(d: dict, m: dict) -> Group:
        whole = feed.message(d, m, apart=True)
        at = whole.plain.index("\n")
        return Group(whole[:at], Padding(whole[at + 1:], (0, 0, 0, 2)))

    def key(self, key: str) -> bool:
        return key in ("pageup", "pagedown") and _scroll(self.query_one(VerticalScroll), key)


# ---------------------------------------------------------------- files


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def marks(diff: str) -> set[int]:
    """The lines of the new file that a diff of it adds or changes."""
    out, at = set(), 0
    for line in diff.split("\n"):
        if found := _HUNK.match(line):
            at = int(found[1])
        elif at and line.startswith("+"):
            out.add(at)
            at += 1
        elif at and line.startswith(" "):
            at += 1
    return out


def sections(patch: bytes) -> list[str]:
    """A patch, cut into the parts of its files."""
    parts = re.split(rb"^(?=diff --git )", patch, flags=re.M)
    return [p.decode("utf-8", "replace") for p in parts if p.startswith(b"diff --git ")]


def changed(patch: bytes, before: bytes = b"") -> list[dict]:
    """The files of a patch, without those that were like this already in `before`, what the agent started from."""
    old = {name: part for (name, _, _), part in zip(patches.changes(before), sections(before))}
    return [{"path": name, "plus": plus, "minus": minus, "gone": "\ndeleted file mode " in part.partition("\n@@")[0], "diff": part}
            for (name, plus, minus), part in zip(patches.changes(patch), sections(patch)) if old.get(name) != part]


class Rows(OptionList):
    can_focus = False


class Files(Side):
    """The files one agent changed: first their names, then one of them in full. While it works they are read from its
    container, and afterwards from the patch that was kept."""

    def __init__(self, open_: bool = False) -> None:
        super().__init__(open_)
        self.files: list[dict] | None = None        # None: not known
        self.more = 0
        self.opened: str | None = None              # the file that is shown
        self.text: dict | None = None               # what is in it: text, diff, problem
        self.live = False
        self.note = ""
        self.of: tuple | None = None                # the turn they are from
        self.looked, self.drawn = 0.0, ""

    def body(self) -> ComposeResult:
        yield Static(classes="side-note", markup=False)
        yield Rows(markup=False)
        with VerticalScroll(can_focus=False):
            yield Static(classes="side-file", markup=False)

    # ---- what there is

    async def look(self, d: dict, client: Client) -> None:
        turns = d.get("turns") or []
        now = turns[-1] if turns and turns[-1]["state"] == "running" and turns[-1]["role"] == "work" else None
        if now:
            if self.display:            # else nobody sees it, and it costs the agent something
                await self.look_inside(d, now, client)
            elif self.of != ("live", now["id"]):
                self.files = None
            return
        last = next((t for t in reversed(turns) if t["patch_digest"]), None)
        of = ("kept", last["job_id"], last["patch_digest"]) if last else ("none",)
        if self.of != of:
            files = []
            if last:
                parent = last.get("parent_digest")
                files = changed(await client.patch(last["job_id"], last["patch_digest"]), await client.patch(last["job_id"], parent) if parent else b"")
            self.of, self.files, self.more, self.live, self.note, self.text = of, files, 0, False, "", None
            if self.opened not in [f["path"] for f in files]:
                self.opened = None
        if last and self.display and (path := self.opened) and self.text is None:
            text = await self.kept(last, path, client)
            if path == self.opened:
                self.text = text

    async def look_inside(self, d: dict, now: dict, client: Client) -> None:
        if self.of != ("live", now["id"]):
            self.of, self.files, self.text, self.looked = ("live", now["id"]), None, None, 0.0
        if time.monotonic() - self.looked < FRESH_S:
            return
        self.looked, self.live, path = time.monotonic(), True, self.opened
        try:
            got = (await client.call("GET", f"/agents/{d['id']}/files", params={"path": path or ""})).json()
        except ApiError as e:
            if e.status is None:
                raise
            self.note = "Its files cannot be read at the moment"         # it is just starting or ending; what was read stays
            return
        self.files, self.more, self.note = got["files"], got["more"], ""
        if path == self.opened:
            self.text = got["file"]

    async def kept(self, turn: dict, path: str, client: Client) -> dict:
        f = next(f for f in self.files or [] if f["path"] == path)
        if f["gone"]:
            return {"text": "", "diff": "", "problem": "this file was deleted"}
        try:
            text = (await client.call("GET", f"/jobs/{turn['job_id']}/patches/{turn['patch_digest']}/file", params={"path": path})).text
        except ApiError as e:
            if e.status is None:
                raise
            return {"text": "", "diff": "", "problem": feed.clean(e, 300)}
        new = "\nnew file mode " in f["diff"].partition("\n@@")[0]
        return {"text": text, "diff": "" if new else f["diff"], "problem": ""}

    # ---- what is seen

    def show(self, name: str) -> None:
        """`name`: the agent's."""
        if not self.display:
            return
        rows, box, f = self.query_one(Rows), self.query_one(VerticalScroll), next((f for f in self.files or [] if f["path"] == self.opened), None)
        rows.display, box.display = not self.opened, bool(self.opened)
        when = f"as {'it is' if self.opened else 'they are'} now, while {name} works" if self.live else f"as {name} left {'it' if self.opened else 'them'}"
        if self.opened:
            back = link("← ", "screen.file_list", GREEN)
            self.tell(Text.assemble(back, link(feed.clean(self.opened, 300), "screen.file_list", "bold"), "  ", self.count(f) if f else ""), "↑↓ scroll · ← all files · esc closes")
        else:
            n = len(self.files or []) + self.more
            self.tell(Text.assemble(("Files", "bold"), (f"  {n} changed" if n else "", MUTED)), "↑↓ choose · enter opens · esc closes" if n else "esc closes")
        self.query_one(".side-note", Static).update(Text(
            self.note or ("Loading" if self.files is None else f"{name} has changed no files{' yet' if self.live else ''}" if not self.files and not self.opened else when),
            AMBER if self.note else MUTED))
        if self.opened:
            self.draw_file()
        else:
            self.drawn = ""
            self.draw_rows(rows)

    @staticmethod
    def count(f: dict) -> Text:
        return Text("deleted", RED) if f["gone"] else Text.assemble((f"+{f['plus']}", GREEN), " ", (f"−{f['minus']}", RED))

    def draw_rows(self, rows: Rows) -> None:
        made = [(f["path"], Text.assemble(feed.clean(f["path"], 300), "  ", self.count(f), no_wrap=True, overflow="ellipsis")) for f in self.files or []]
        at = rows.highlighted
        chosen = rows.get_option_at_index(at).id if at is not None and at < rows.option_count else None
        if made != [((o := rows.get_option_at_index(i)).id, o.prompt) for i in range(rows.option_count)]:
            rows.clear_options()
            rows.add_options([Option(t, id=p) for p, t in made])
            paths = [p for p, _ in made]
            rows.highlighted = paths.index(chosen) if chosen in paths else 0 if paths else None

    def draw_file(self) -> None:
        t, box, view = self.text, self.query_one(VerticalScroll), self.query_one(".side-file", Static)
        made = f"{self.opened} {t and (t['problem'], hash(t['text']), hash(t['diff']))}"
        if made == self.drawn:
            return
        first, self.drawn = not self.drawn.startswith(f"{self.opened} ") or self.drawn.endswith(" None"), made
        if t is None:
            return view.update(Text("Loading", MUTED))
        if t["problem"]:
            return view.update(Text(feed.clean(t["problem"], 300).capitalize(), MUTED))
        lines = feed.clean(t["text"].expandtabs(4), 2_000_000).split("\n")
        new, text = marks(t["diff"]), "\n".join(lines[:LINES])

        def code(until: int | None = None) -> Syntax:
            return Syntax(text, Syntax.guess_lexer(self.opened or ""), theme="ansi_dark", background_color=PANEL, word_wrap=True,
                          line_numbers=True, highlight_lines=new, line_range=(1, until) if until else None)
        view.update(Group(code(), Text(f"\n{len(lines) - LINES} more lines are not shown", MUTED)) if len(lines) > LINES else code())
        if first:
            def go() -> None:           # only now it is known how wide it is, and so how many rows the lines above take
                above = min(new, default=1) - 4         # it opens a little before the first change
                wide = self.app.console.options.update(width=max(20, view.size.width), height=None)
                box.scroll_to(y=len(self.app.console.render_lines(code(above), wide)) if above > 0 else 0, animate=False)
            self.call_after_refresh(go)

    # ---- what the person does

    def choose(self, path: str | None) -> None:
        self.opened, self.text, self.looked, self.drawn = path, None, 0.0, ""
        self.screen.looked_at_files()           # type: ignore[attr-defined]

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.choose(event.option.id)

    def key(self, key: str) -> bool:
        if self.opened:
            if key == "left":
                self.choose(None)
            return key in ("left", "right", "enter") or _scroll(self.query_one(VerticalScroll), key)
        rows = self.query_one(Rows)
        if not rows.option_count or key in ("left", "right"):
            return False
        go = {"up": rows.action_cursor_up, "down": rows.action_cursor_down, "pageup": rows.action_page_up, "pagedown": rows.action_page_down,
              "home": rows.action_first, "end": rows.action_last, "enter": rows.action_select}
        if key in go:
            go[key]()
        return key in go
