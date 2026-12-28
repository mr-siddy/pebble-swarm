"""The line a person writes in: for the swarm in the chat, for one agent on its page."""
from __future__ import annotations

from textual import events
from textual.binding import Binding
from textual.message import Message
from textual.widgets import TextArea


class Prompt(TextArea):
    """Enter sends, ctrl+j makes a new line, and the arrows walk through what was sent before."""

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

    def taken(self, key: str) -> bool:
        """Whether something else than this line uses the key."""
        return False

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
