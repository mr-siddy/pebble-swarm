"""One agent's terminal: what it was told, the commands it ran with what they printed, and what it said, turn by turn.
Drawn from GET /agents/{id}."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Callable

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.table import Table
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Static

from swarm.tui import feed
from swarm.tui.theme import AMBER, GREEN, MUTED, PROMPT, RED, SPINNER, TEAL

SHOWN_LINES = 8             # of what a command printed; ctrl+o shows all that was kept
FROM = {"you": "You", "orchestrator": "Orchestrator", "swarm": "Swarm"}


@dataclass(frozen=True)
class Entry:
    key: str
    classes: str
    draw: Callable[[], RenderableType]      # called only if `made`, what it is drawn from, is new
    made: str


def _told(who: str, text: str, note: str = "", tone: str = MUTED, given: list[dict] = (), look: str = "bold") -> Text:
    out = Text.assemble((f"{PROMPT} ", MUTED), (f"{who}  ", look), feed.clean(text).strip(), *feed.with_files(given))
    if note:
        out.append(f"\n  {note}", tone)
    return out


def _said(m: dict, asks: bool = False) -> RenderableType:
    """What an agent and another one said to each other. `asks`: this is what it was woken for."""
    name, look = feed.clean(m["name"], 40), f"bold {feed.tint(m['name'])}"
    if m["way"] == "from":
        return _told(f"{name} asks" if asks else name, m["text"], look=look)
    return Padding(Text.assemble(("→ ", MUTED), (f"{name}  ", look), feed.clean(m["text"]).strip()), (0, 0, 0, 2))


def _noted(m: dict) -> RenderableType:
    """What an agent wrote into the project's log."""
    words = {"proven": "proven", "failed": "does not work"}.get(m["label"], "not proven")
    if m["label"] == "proven" and m.get("failed"):
        words = "does not work, proven"
    out = Text.assemble(("✎ ", MUTED), (f"noted, {words}  ", MUTED), feed.clean(m["text"]).strip())
    if m.get("files"):
        out.append(f"\n  {feed.clean(', '.join(m['files']), 300)}", MUTED)
    return Padding(out, (0, 0, 0, 2))


def _output(s: dict, everything: bool) -> RenderableType | None:
    lines = feed.clean(s.get("output"), 4_000).rstrip().split("\n")
    if lines == [""]:
        return None
    hidden = 0 if everything else max(0, len(lines) - SHOWN_LINES)
    out = Text("\n".join(lines[hidden:]), MUTED)
    if hidden:
        out = Text.assemble((f"… {hidden} lines before (ctrl+o shows them)\n", MUTED), out)
    return Padding(out, (0, 0, 0, 4))


def step(s: dict, tick: int = 0, everything: bool = False) -> RenderableType:
    """A command as it was typed and what it printed; anything else in words."""
    if s["kind"] == "say":
        return Padding(Markdown(feed.clean(s.get("output") or s["text"]), hyperlinks=False), (0, 0, 0, 2))
    if s["kind"] not in ("run", "test"):
        line = Text.assemble("  ", feed.step(s))
        out = _output(s, True) if everything else None
        return Group(line, out) if out else line
    line = Text.assemble(("  $ ", GREEN), (feed.clean(s["text"], 2_000), "bold"))
    if s["ok"] is None:
        line.append(f"  {SPINNER[tick % len(SPINNER)]}", AMBER)
    elif s["ok"] is False:
        words = feed.clean(s.get("detail"), 200) or "failed"
        line.append(f"  {words}", MUTED if words == "interrupted" else RED)
    elif s.get("detail"):
        line.append(f"  {feed.clean(s['detail'], 200)}", GREEN)
    out = _output(s, everything)
    return Group(line, out) if out else line


def end(t: dict) -> Text | None:
    """What became of a turn, in one line."""
    if t["state"] == "running":
        return None
    took = f"  {feed.took((b - a).total_seconds())}" if (a := feed.when(t["started_at"])) and (b := feed.when(t["ended_at"])) else ""
    if t["state"] == "lost" or t.get("ended_by") == "stopped":
        words, wrong = feed.ENDS.get(t.get("lost_reason") or t.get("ended_by") or "", ("stopped", True))
        return Text.assemble("  ", (words, RED if wrong else MUTED), (took, MUTED))
    if not t.get("patch_digest"):
        return Text.assemble(("  Done", MUTED), (took, MUTED))
    words, tone = {None: ("its changes are not checked yet", AMBER), "pass": ("its changes passed", TEAL)}.get(
        t.get("verdict"), ("its changes did not pass", RED))
    return Text.assemble("  ", (words, tone), (took, MUTED))


def _same(a: str, b: str) -> bool:
    a, b = " ".join(a.split())[:200], " ".join(b.split())[:200]
    return bool(a) and (a.startswith(b.rstrip("…")) or b.startswith(a)) if b else False


WAITS = {"telling": "gets this in a moment", "waiting": "waits until the swarm is done with what it does now", "started": "starting"}


def entries(d: dict, tick: int = 0, everything: bool = False) -> list[Entry]:
    out: list[Entry] = []
    turns = d.get("turns", [])
    told: dict[str, list[dict]] = {}
    for m in d.get("messages", []):
        if m["state"] == "told":
            told.setdefault(m["attempt_id"], []).append(m)

    def add(key: str, draw: Callable, *made, classes: str = "") -> None:
        out.append(Entry(key, classes, partial(draw, *made), str(made)))

    for t in turns:
        said, steps, over = t.get("said") or [], t.get("steps") or [], t["state"] != "running"
        if t["role"] == "reply":        # it was woken to answer another agent
            asked = next((m for m in said if m["way"] == "from"), None)
            said = [m for m in said if m is not asked and not (over and m["way"] == "to" and _same(t.get("summary") or "", m["text"]))]
            add(t["id"], _said, asked or {"way": "from", "name": "Another agent", "text": t["task"] or ""}, True, classes="mine")
        else:
            add(t["id"], _told, FROM.get(t["from"], "Swarm"), t["task"] or "Go on", classes="mine")
        heard = sorted([(m["told_at"], m) for m in told.pop(t["id"], [])] + [(m["at"], m) for m in (*said, *(t.get("noted") or []))], key=lambda x: x[0])

        def hear(m: dict) -> None:
            if "label" in m:
                add(f"{t['id']}/note-{m['id']}", _noted, m)
            elif "way" in m:
                add(f"{t['id']}/say-{m['id']}", _said, m, classes="mine" if m["way"] == "from" else "")
            else:
                add(m["id"], _told, "You", m["text"], "", MUTED, m.get("files", ()), classes="mine")

        for s in steps:
            while heard and heard[0][0] <= s["started_at"]:
                hear(heard.pop(0)[1])
            add(f"{t['id']}/{s['id']}", step, s, tick if s["ok"] is None and not over else 0, everything)
        for _, m in heard:
            hear(m)
        if not over and not steps:
            add(f"{t['id']}/start", lambda n: Text(f"  {SPINNER[n % len(SPINNER)]} Starting", MUTED), tick)
        last = steps[-1] if steps and steps[-1]["kind"] == "say" else None
        if over and t.get("summary") and not (last and _same(t["summary"], last.get("output") or last["text"])):
            add(f"{t['id']}/said", step, {"kind": "say", "text": t["summary"]})
        if over and t.get("error"):
            add(f"{t['id']}/error", lambda e: Text(f"  {feed.clean(e, 2_000)}", RED), t["error"])
        if over:
            add(f"{t['id']}/end", end, {k: t.get(k) for k in ("state", "ended_by", "lost_reason", "patch_digest", "verdict", "started_at", "ended_at")})
    jobs, newest = {t["job_id"] for t in turns}, turns[-1]["started_at"] if turns else ""
    for m in d.get("messages", []):
        if m["state"] in ("started", "failed") and m["at"] < newest:        # long ago
            continue
        if m["state"] in WAITS and m.get("job_id") not in jobs:
            note = f"{feed.clean(d['name'], 40)} {WAITS['telling']}" if m["state"] == "telling" else WAITS[m["state"]]
            add(m["id"], _told, "You", m["text"], note, AMBER, m.get("files", ()), classes="mine")
        elif m["state"] == "failed":
            add(m["id"], _told, "You", m["text"], feed.clean(m["facts"].get("failed"), 500), RED, m.get("files", ()), classes="mine")
    return out


def stay_at_end(box: VerticalScroll) -> None:
    """Call this when something is added to `box`: a reader at its end stays there, one who is scrolling away is left alone.
    From then on Textual does it: whenever the box is laid out, also behind another view, and until the reader scrolls."""
    if not box.is_anchored and box.scroll_target_y >= box.max_scroll_y - 1:         # where they are going, not where they are
        box.anchor()


class Terminal(VerticalScroll):
    """It stays at its newest line while the reader is there."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.views: dict[str, tuple[Static, str]] = {}      # each line, and what it was made of
        self.of: str | None = None

    def show(self, d: dict | None, tick: int = 0, everything: bool = False, at: str | None = None, empty: str = "") -> None:
        """`at`: the step to look at first, instead of the newest line."""
        new, of = entries(d, tick, everything) if d else [], (d or {}).get("id") or empty
        if not new:
            new = [Entry("empty", "", lambda: Text(empty, MUTED), empty)]
        first = of != self.of
        if first or list(self.views) != [e.key for e in new[:len(self.views)]]:
            self.of, self.views = of, {}
            self.remove_children()
        if not first:
            stay_at_end(self)
        fresh, chosen = [], None
        for e in new:
            view, made = self.views.get(e.key, (None, ""))
            if view is None:
                picked = bool(at) and e.key.endswith(f"/{at}")
                view = Static(e.draw(), markup=False, classes=f"{e.classes} {'chosen' if picked else ''}")
                fresh.append(view)
                chosen = view if picked else chosen
            elif made != e.made:
                view.update(e.draw())
            self.views[e.key] = (view, e.made)
        if fresh:
            self.mount_all(fresh)
        if first and chosen:
            self.call_after_refresh(lambda: self.scroll_to_widget(chosen, animate=False, center=True))
        elif first:
            self.call_after_refresh(lambda: self.scroll_end(animate=False))


def head(d: dict, colour: str, stats: list[Text]) -> Table:
    """Who the agent is and how it does, for the top of its page."""
    turn = d["turns"][-1] if d.get("turns") else None
    cli, version = (turn or {}).get("cli") or "", ((turn or {}).get("vitals") or {}).get("program")
    program = f"{feed.PROGRAMS.get(cli, feed.clean(cli, 40))} {feed.clean(version, 40)}".strip()
    what = " · ".join(x for x in (program, feed.clean(d.get("source"), 60), feed.clean(d.get("project"), 60)) if x)
    state = ("working", GREEN) if d.get("working") else ("ready", MUTED) if d.get("can_talk") else ("", MUTED)
    grid = Table.grid(padding=(0, 4))
    grid.add_row(Text.assemble(("● ", colour), (feed.clean(d.get("name"), 40), f"bold {colour}"), "  ", state, "\n  ", (what, MUTED)),
                 Text("\n").join(stats[:3]), Text("\n").join(stats[3:6]))
    return grid
