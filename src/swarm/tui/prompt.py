"""The line a person writes in: for the swarm in the chat, for one agent on its page."""
from __future__ import annotations

import asyncio

from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.message import Message
from textual.widgets import OptionList, TextArea
from textual.widgets.option_list import Option

from swarm.tui import attach
from swarm.tui.theme import MUTED


class Prompt(TextArea):
    """Enter sends, ctrl+j makes a new line, and the arrows walk through what was sent before. While the menu below it is
    open they walk the menu, and enter or tab takes the line. ctrl+v pastes images, too."""

    class Sent(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    BINDINGS = [Binding("ctrl+j", "newline", show=False)]

    def __init__(self, **kwargs) -> None:
        super().__init__(compact=True, highlight_cursor_line=False, classes="prompt", **kwargs)
        self.sent_before: list[str] = []
        self.at = 0

    def action_newline(self) -> None:
        self.insert("\n")

    def remember(self, text: str) -> None:
        self.sent_before.append(text)
        self.at = len(self.sent_before)

    def fill(self, text: str) -> None:
        self.text = text
        self.move_cursor(self.document.end)

    # ---- the menu of files

    @property
    def menu(self) -> OptionList:
        return self.screen.query_one("#menu", OptionList)

    def typing(self) -> str | None:
        """The path after @ that the cursor stands behind."""
        row, column = self.cursor_location
        return attach.typing(self.document.get_line(row)[:column])

    def offer(self, rows: list[tuple[str, str, str]]) -> None:
        """Open the menu with (id, what is shown, about it); close it if there are none."""
        menu = self.menu
        menu.clear_options()
        wide = max((len(r[1]) for r in rows if r[2]), default=0) + 3
        menu.add_options([Option(Text.assemble(f"{shown:<{wide}}" if about else shown, (about, MUTED), no_wrap=True, overflow="ellipsis"), id=key)
                          for key, shown, about in rows])
        menu.display, menu.highlighted = bool(rows), 0 if rows else None

    def complete(self, path: str) -> None:
        """Put `path` in the place of what is typed after @."""
        if (typed := self.typing()) is None:
            return
        row, column = self.cursor_location
        before = self.document.get_line(row)[:column]
        start = before.rindex("@", 0, column - len(typed))
        self.replace(attach.written(path) + ("" if path.endswith("/") else " "), (row, start), (row, column))
        self.move_cursor(self.selection.end)

    def take(self, send: bool) -> None:
        """Use the highlighted line of the menu."""
        menu = self.menu
        if menu.highlighted is not None:
            path = menu.get_option_at_index(menu.highlighted).id or ""
            self.offer([])
            self.complete(path)

    def taken(self, key: str) -> bool:
        """Whether something else than this line uses the key."""
        if not self.menu.display or key not in ("up", "down", "tab", "enter"):
            return False
        if key in ("up", "down"):
            self.menu.action_cursor_up() if key == "up" else self.menu.action_cursor_down()
        else:
            self.take(send=key == "enter")
        return True

    # ---- pasting

    def tell(self, words: str) -> None:
        """Say why something did not work."""

    async def action_paste(self) -> None:
        try:
            clip = await asyncio.to_thread(attach.clipboard)
            if clip.files:
                await self.add(clip.files)
            elif clip.png:
                self.insert(self.app.add_image("image.png", clip.png) + " ")        # type: ignore[attr-defined]
            elif clip.text:
                self.insert(clip.text)
            else:
                self.tell("There is nothing on the clipboard")
        except attach.AttachError as e:
            self.tell(str(e))

    async def add(self, files: list) -> None:
        for f in files:
            if f.suffix.lower() in attach.IMAGES:
                self.insert(self.app.add_image(*await asyncio.to_thread(attach.image, f)) + " ")      # type: ignore[attr-defined]
            else:
                self.insert(attach.written(attach.shown(f, self.app.folder)) + " ")       # type: ignore[attr-defined]

    async def _on_paste(self, event: events.Paste) -> None:
        files = attach.dropped(event.text)
        if event.text and not files:
            return                  # the text goes in as always
        event.stop()
        event.prevent_default()
        if not files:               # cmd+v with an image on the clipboard: some terminals paste nothing then
            return await self.action_paste()
        try:
            await self.add(files)
        except attach.AttachError as e:
            self.tell(str(e))

    async def _on_key(self, event: events.Key) -> None:
        key = event.key
        if self.taken(key):
            pass
        elif key == "enter":
            if text := self.text.strip():
                self.fill("")
                self.post_message(self.Sent(text))
        elif key in ("up", "down") and self.sent_before and self.cursor_location[0] == (0 if key == "up" else self.document.line_count - 1):
            self.at = min(max(self.at + (-1 if key == "up" else 1), 0), len(self.sent_before))
            self.fill(self.sent_before[self.at] if self.at < len(self.sent_before) else "")
        else:
            return await super()._on_key(event)
        event.stop()
        event.prevent_default()
