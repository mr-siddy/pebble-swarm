"""The other views next to the chat: Agents (swarms, their agents, their work, in three columns), one agent in full,
and Graph, a tree of all of them. All of it is read from swarmd again and again while a view is open."""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from rich.console import Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.syntax import Syntax
from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from swarm.tui import feed, graph, patches, replay
from swarm.tui.client import ApiError
from swarm.tui.theme import AMBER, DOT, GREEN, MUTED, RED, SAND, SPINNER, agent_colour

if TYPE_CHECKING:
    from swarm.tui.app import SwarmApp

LOOK_S, LIVE_S, FRAME_S = 1.0, 0.5, 0.1        # between two looks; while a swarm works; between two pictures
VIEWS = (("chat", "Chat"), ("agents", "Agents"), ("graph", "Graph"))


class Bar(Static):
    """The names of the views, and what is going on in one line."""

    def __init__(self, here: str) -> None:
        super().__init__(classes="bar", markup=False)
        self.here, self.until = here, 0.0

    def hint(self, words: str) -> None:
        """An answer to a key; it stays for a moment."""
        self.until = 0.0
        self.tell(Text(words, AMBER))
        self.until = time.monotonic() + 3

    def tell(self, facts: Text | str = "") -> None:
        if time.monotonic() < self.until:
            return
        line = Text(no_wrap=True, overflow="ellipsis")
        for name, label in VIEWS:
            line.append(f" {label} ", "bold reverse" if name == self.here else MUTED)
            line.append(" ")
        line.append(" ")
        line.append_text(facts if isinstance(facts, Text) else Text(facts, MUTED))
        self.update(line)

    def on_click(self, event: events.Click) -> None:
        at = 0
        for name, label in VIEWS:
            if at <= event.x - self.styles.padding.left < at + len(label) + 2:
                self.app.show(name)     # type: ignore[attr-defined]
            at += len(label) + 3


class View(Screen):
    """A screen that asks for its facts again and again while it is in front."""
    app: "SwarmApp"
    BINDINGS = [Binding("escape", "back", show=False), Binding("tab", "app.turn(1)", show=False, priority=True)]

    def __init__(self) -> None:
        super().__init__()
        self.wake, self.trouble = asyncio.Event(), ""

    def on_mount(self) -> None:
        self.watch_swarmd()

    def in_front(self) -> bool:
        """Not Textual's is_current, which also counts screens behind a see-through one."""
        return self.app.screen_stack[-1:] == [self]

    def on_screen_resume(self) -> None:
        self.wake.set()

    @work(group="look", exclusive=True)
    async def watch_swarmd(self) -> None:
        while True:
            self.wake.clear()           # always, or the wait below would never wait
            if self.in_front():
                try:
                    await self.look()
                    self.trouble = ""
                except ApiError as e:
                    self.trouble = "Pebble Swarm is still starting" if self.app.starting() else \
                        "Reconnecting" if e.status is None else feed.clean(e, 200)
                if self.in_front():         # it may have been left meanwhile
                    self.draw()
            try:
                live = self.app.world and any(s["state"] != "closed" for s in self.app.world["swarms"])
                await asyncio.wait_for(self.wake.wait(), LIVE_S if live else LOOK_S)
            except TimeoutError:
                pass

    async def look(self) -> None:
        raise NotImplementedError

    def draw(self) -> None:
        raise NotImplementedError

    def action_back(self) -> None:
        self.app.show("chat")


def _s(n: int, what: str) -> str:
    return f"{n} {what}{'s' * (n != 1)}"


def swarm_row(s: dict, now: str, tick: int) -> Text:
    (mark, colour, words), working, age = feed.doing(s), s["state"] != "closed", feed.age(s, now)
    return Text.assemble((SPINNER[tick % len(SPINNER)] if working else mark, colour), " ", feed.title(s["name"]), "\n",
                         (f"  {words}", colour), (f" · {_s(len(s['agents']), 'agent')} · {age}", MUTED), no_wrap=True, overflow="ellipsis")


def agent_lines(d: dict, a: dict, nth: int, tick: int = 0) -> list[Text]:
    """Who an agent is, what runs it, and what it does now or what became of it."""
    working, colour = a["state"] == "running", agent_colour(nth)
    words, tone = feed.verdict(d, a)
    steps, version = a.get("steps") or [], feed.clean((a.get("vitals") or {}).get("program"), 40)
    runs = " ".join(x for x in (feed.program(d, a), version) if x)
    why = feed.reason(d, a)
    return [Text.assemble((SPINNER[tick % len(SPINNER)] if working else DOT, colour), " ",
                          (feed.clean(a.get("name") or "Agent", 40), f"bold {colour}"), (f"  {feed.lasted(d, a)}", MUTED)),
            Text(" · ".join(x for x in (runs, feed.clean(a["source"], 60)) if x), MUTED),
            feed.step(steps[-1]) if working and steps else Text(f"{words}: {why}" if why else words, tone)]


def agent_row(d: dict, a: dict, nth: int, tick: int, full: bool = True) -> Text:
    who, runs, now = agent_lines(d, a, nth, tick)
    from_ = feed.given(d, a)
    lines = [runs, *([Text.assemble(("checks  " if feed.checks(d, a) else "went on ", MUTED), from_)] if from_ else []),
             *feed.stats(d, a, agent_colour(nth)), now] if full else [runs, now]
    out = Text("\n  ").join([who, *lines])
    if full:
        out.append("\n")
    out.no_wrap, out.overflow = True, "ellipsis"
    return out


def step_row(a: dict, s: dict, wrap: bool = False) -> Text:
    start, then = feed.when(a["started_at"]), feed.when(s["started_at"])
    at = max(0, int((then - start).total_seconds())) if start and then else 0
    out = Text.assemble((f"{at // 60:>3}:{at % 60:02d}  ", MUTED), feed.step(s))
    out.no_wrap, out.overflow = not wrap, "fold" if wrap else "ellipsis"
    return out


# ---------------------------------------------------------------- the agent view


class Column(OptionList):
    """A list whose rows change while it is looked at: the chosen row stays chosen."""

    def __init__(self, id: str) -> None:
        super().__init__(id=id, markup=False)
        self.ids: list[str] = []
        self.rows: list[Text] = []
        self.filling = False

    def watch_highlighted(self, highlighted: int | None) -> None:
        """A choice counts at once: a redraw may come before any message about it."""
        super().watch_highlighted(highlighted)
        if not self.filling and self.chosen:
            self.screen.moved(self, self.chosen)        # type: ignore[attr-defined]

    def fill(self, rows: list[tuple[str, Text]], chosen: str | None) -> None:
        ids, self.filling = [r[0] for r in rows], True
        if ids[:len(self.ids)] == self.ids:
            for i, (old, (_, new)) in enumerate(zip(self.rows, rows)):
                if old != new:
                    self.replace_option_prompt_at_index(i, new)
            self.add_options([Option(text) for _, text in rows[len(self.ids):]])
        else:
            self.clear_options()
            self.add_options([Option(text) for _, text in rows])
        self.ids, self.rows = ids, [r[1] for r in rows]
        at = ids.index(chosen) if chosen in ids else 0 if ids else None
        if self.highlighted != at:
            self.highlighted = at
        self.filling = False

    @property
    def chosen(self) -> str | None:
        return self.ids[self.highlighted] if self.highlighted is not None and self.highlighted < len(self.ids) else None


class Agents(View):
    BINDINGS = [Binding("left", "column(-1)", show=False), Binding("right", "column(1)", show=False),
                Binding("g", "graph", show=False)]

    def compose(self) -> ComposeResult:
        yield Bar("agents")
        with Horizontal(id="columns"):
            for box, title, rows in (("one", "Swarms", "swarms"), ("two", "Agents", "team"), ("three", "Work", "steps")):
                with Vertical(id=box):
                    yield Static(Text(title, "bold"), id=f"{rows}-title", markup=False)
                    yield Column(rows)
        yield Static("↑↓ choose · ←→ column · enter opens the agent · g graph · tab next view · esc chat", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one("#swarms").focus()
        self.set_interval(FRAME_S, self.spin)
        self.step: str | None = None        # the chosen row of the work; None: the newest

    def column(self, name: str) -> Column:
        return self.query_one(f"#{name}", Column)

    async def look(self) -> None:
        await self.app.load_world()
        swarms = self.app.world["swarms"]
        if swarms and not any(s["job_id"] == self.app.job for s in swarms):
            self.app.job = next((s for s in reversed(swarms) if s["state"] != "closed"), swarms[-1])["job_id"]
        if self.app.job and swarms:
            await self.app.load_detail(self.app.job)

    def spin(self) -> None:
        if self.in_front() and self.app.world and any(s["state"] != "closed" for s in self.app.world["swarms"]):
            self.draw()

    def draw(self) -> None:
        w, d = self.app.world, self.app.details.get(self.app.job or "")
        bar = self.query_one(Bar)
        if not w:
            return bar.tell(Text(self.trouble or "Loading", AMBER))
        busy = [s for s in w["swarms"] if s["state"] != "closed"]
        agents = sum(a["state"] == "running" for s in busy for a in s["agents"])
        bar.tell(Text(self.trouble, AMBER) if self.trouble else
                 f"{_s(w['total'], 'swarm')} · {_s(agents, 'agent')} working" if w["swarms"] else "No swarm yet. Go to the chat and say what to do.")
        self.column("swarms").fill([(s["job_id"], swarm_row(s, w["now"], self.app.tick)) for s in reversed(w["swarms"])], self.app.job)
        team = feed.agents(d) if d else []
        if team and self.app.agent not in [a["id"] for a in team]:
            self.app.agent = next((a for a in team if a["state"] == "running"), team[0])["id"]
        rows = [(a["id"], agent_row(d or {}, a, i, self.app.tick)) for i, a in enumerate(team)]
        column = self.column("team")
        if sum(len(text.split("\n", allow_blank=True)) for _, text in rows) > column.size.height > 0:        # then only the chosen one in full
            rows = [(k, text if k == self.app.agent else agent_row(d or {}, a, i, self.app.tick, full=False)) for i, ((k, text), a) in enumerate(zip(rows, team))]
        column.fill(rows, self.app.agent)
        a = next((a for a in team if a["id"] == self.app.agent), None)
        steps = (a.get("steps") or []) if a else []
        ids = [str(s["id"]) for s in steps]
        if self.step not in ids:
            self.step = None
        self.column("steps").fill([(str(s["id"]), step_row(a or {}, s)) for s in steps], self.step or (ids[-1] if ids else None))
        self.query_one("#steps-title", Static).update(self.about(d, a))

    def about(self, d: dict | None, a: dict | None) -> Text:
        out = Text("Work\n", "bold") if a is None else Text.assemble((feed.clean(a.get("name"), 40), "bold"), ("  ", ""), feed.verdict(d or {}, a), "\n")
        if d is None:
            return out.append("Loading", MUTED) if self.app.world and self.app.world["swarms"] else out
        goal = " ".join(feed.clean(d.get("goal"), 400).split())
        out.append(goal if len(goal) <= 160 else goal[:159] + "…", MUTED)
        if a is None:
            out.append("\n\nGetting the swarm ready" if d.get("state") != "closed" else "\n\nNo agent worked on this", MUTED)
        elif not a.get("steps"):
            out.append("\n\nStarting" if a["state"] == "running" else "\n\nIts steps were not recorded", MUTED)
        return out

    def moved(self, column: Column, chosen: str) -> None:
        if column.id == "swarms" and chosen != self.app.job:
            self.app.job, self.app.agent, self.step = chosen, None, None
            self.wake.set()
        elif column.id == "team" and chosen != self.app.agent:
            self.app.agent, self.step = chosen, None
        elif column.id == "steps":
            self.step = None if chosen == column.ids[-1] else chosen
            return
        else:
            return
        self.draw()

    @on(OptionList.OptionSelected)
    def entered(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "swarms":
            self.column("team").focus()
        elif self.app.job and self.app.agent:
            step = self.column("steps").chosen if event.option_list.id == "steps" else None
            self.app.push_screen(Panel(self.app.job, self.app.agent, step))

    def action_column(self, by: int) -> None:
        names = ["swarms", "team", "steps"]
        here = next((i for i, n in enumerate(names) if self.column(n).has_focus), 0)
        self.column(names[min(max(here + by, 0), 2)]).focus()

    def action_graph(self) -> None:
        if self.app.job:
            self.app.show("graph", job=self.app.job)


# ---------------------------------------------------------------- one agent


class Panel(View):
    """Everything one agent did, its answer and its changes."""
    BINDINGS = [Binding("left", "other(-1)", show=False), Binding("right", "other(1)", show=False), Binding("d", "diff", show=False)]

    def __init__(self, job: str, agent: str, step: str | None = None) -> None:
        super().__init__()
        self.job, self.agent, self.step = job, agent, step
        self.lines: list[Static] = []
        self.shown: list[Text] = []
        self.patch: bytes | None = None
        self.files: list[tuple[str, int, int]] = []
        self.placed = False

    def compose(self) -> ComposeResult:
        yield Bar("agents")
        with VerticalScroll():
            yield Static(id="top", markup=False)
            yield Static(id="end", markup=False)
        yield Static("↑↓ scroll · ←→ other agents · d its changes · tab next view · esc back", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one(VerticalScroll).focus()

    def find(self) -> tuple[dict, dict, int] | None:
        d = self.app.details.get(self.job)
        return next(((d, a, i) for i, a in enumerate(feed.agents(d)) if a["id"] == self.agent), None) if d else None

    async def look(self) -> None:
        await self.app.load_detail(self.job)
        if (found := self.find()) and (digest := found[1]["patch_digest"]) and self.patch is None:
            try:
                self.patch = await self.app.client.patch(self.job, digest)
                self.files = await asyncio.to_thread(patches.changes, self.patch)
            except ApiError as e:
                if e.status is None:
                    raise
                self.patch = b""        # its file is gone

    def draw(self) -> None:
        found, bar = self.find(), self.query_one(Bar)
        if not found:
            return bar.tell(Text(self.trouble or "Loading", AMBER))
        d, a, nth = found
        bar.tell(Text(self.trouble, AMBER) if self.trouble else feed.title(d.get("name")))
        box = self.query_one(VerticalScroll)
        low = box.scroll_offset.y >= box.max_scroll_y - 1
        self.query_one("#top", Static).update(self.about(d, a, nth))
        steps, end = a.get("steps") or [], self.query_one("#end", Static)
        rows = [step_row(a, s, wrap=True) for s in steps]
        fresh = [Static(r, markup=False, classes="chosen" if str(s["id"]) == self.step else "") for r, s in
                 list(zip(rows, steps))[len(self.lines):]]
        for view, old, new in zip(self.lines, self.shown, rows):
            if old != new:
                view.update(new)
        for view, s in zip(self.lines, steps):      # only the newest steps come, so a row's step can change
            view.set_class(str(s["id"]) == self.step, "chosen")
        if fresh:
            box.mount_all(fresh, before=end)
        self.lines, self.shown = self.lines + fresh, rows
        end.update(self.result(a))
        if not self.placed:
            self.placed = True
            chosen = next((v for v in self.lines if v.has_class("chosen")), None)
            if chosen:
                self.call_after_refresh(lambda: box.scroll_to_widget(chosen, animate=False, center=True))
            elif a["state"] == "running":
                self.call_after_refresh(lambda: box.scroll_end(animate=False))
        elif low and fresh:
            self.call_after_refresh(lambda: box.scroll_end(animate=False))

    def about(self, d: dict, a: dict, nth: int) -> Text:
        calls = a.get("calls") or []
        by = feed.built_on(d, a)
        facts = [feed.program(d, a), feed.clean(a["source"], 60), "planning" if a["role"] == "plan" else "", feed.lasted(d, a),
                 _s(len(calls), "model call") if calls else "", f"{'checks' if feed.checks(d, a) else 'built on'} {feed.clean(by.get('name'), 40)}'s changes" if by else ""]
        out = Text.assemble((f"{DOT} ", agent_colour(nth)), (feed.clean(a.get("name") or "Agent", 40), f"bold {agent_colour(nth)}"),
                            "  ", feed.verdict(d, a), "\n", ("  " + " · ".join(f for f in facts if f), MUTED), "\n")
        if why := feed.reason(d, a):
            out.append(f"  {why}\n", RED)
        for line in feed.stats(d, a, agent_colour(nth)):
            out.append("  ").append_text(line).append("\n")
        if goal := feed.clean(d.get("goal"), 1_500):
            out.append("\nTask\n", "bold").append(goal + "\n")
        out.append("\nWork\n" if a.get("steps") else "\nIts steps were not recorded\n" if a["state"] != "running" else "\nStarting\n",
                   "bold" if a.get("steps") else MUTED)
        return out

    def result(self, a: dict):
        out: list = []
        if a.get("error") and a["state"] != "running":
            out += [Text("\nError", f"bold {RED}"), Text(feed.clean(a["error"], 2_000))]
        if a["state"] != "running" and a.get("summary"):
            out += [Text("\nAnswer", "bold"), Markdown(feed.clean(a["summary"]), hyperlinks=False)]
        if self.files:
            out.append(Text("\nChanged files", "bold"))
            out += [Text.assemble(feed.clean(n, 300), (f"  +{p}", GREEN), (f" −{m}", RED)) for n, p, m in self.files]
        return Group(*out, Text(""))

    def action_other(self, by: int) -> None:
        if found := self.find():
            team = feed.agents(found[0])
            nth = min(max(found[2] + by, 0), len(team) - 1)
            if nth != found[2]:
                self.app.agent = team[nth]["id"]
                self.app.switch_screen(Panel(self.job, team[nth]["id"]))

    def action_diff(self) -> None:
        if self.patch:
            self.app.push_screen(DiffScreen(self.patch))
        else:
            self.query_one(Bar).hint("This agent has no changes to show")

    def action_back(self) -> None:
        self.app.pop_screen()


class DiffScreen(Screen):
    BINDINGS = [Binding("escape,q", "app.pop_screen", show=False)]

    def __init__(self, patch: bytes) -> None:
        super().__init__()
        self.patch = feed.clean(patch.decode("utf-8", "replace"), 500_000)

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Syntax(self.patch, "diff", theme="ansi_dark", background_color="default", word_wrap=True))
        yield Static("↑ ↓ scroll · esc back", classes="keys")

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()


# ---------------------------------------------------------------- messages


def messages(d: dict | None, room: int) -> Text:
    """Who told whom what in a swarm: the newest, under a title."""
    said = (d or {}).get("messages") or []
    out = Text.assemble(("Messages", "bold"), no_wrap=True, overflow="ellipsis")
    if not said:
        return out.append("  Loading" if d is None else "  none yet", MUTED)
    kept = said[-max(1, room - 1):]
    out.append(f"  {len(said) - len(kept)} earlier, m shows all" if len(said) > len(kept) else "  m shows them with all notes", MUTED)
    for m in kept:
        out.append("\n").append_text(feed.message(d or {}, m))
    return out


class Talk(View):
    """Everything that was said in one swarm, with the notes the agents wrote for each other."""

    def __init__(self, job: str) -> None:
        super().__init__()
        self.job, self.told = job, ""

    def compose(self) -> ComposeResult:
        yield Bar("graph")
        with VerticalScroll():
            yield Static(id="all", markup=False)
        yield Static("↑↓ scroll · tab next view · esc back", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one(VerticalScroll).focus()

    async def look(self) -> None:
        await self.app.load_detail(self.job)

    def draw(self) -> None:
        d, bar = self.app.details.get(self.job), self.query_one(Bar)
        if self.trouble or not d:
            return bar.tell(Text(self.trouble or "Loading", AMBER))
        bar.tell(feed.title(d.get("name")))
        told = str([(m["id"], m["good"]) for m in d.get("messages", [])]) + d["state"]
        if told == self.told:
            return
        self.told, box = told, self.query_one(VerticalScroll)
        low, first = box.scroll_offset.y >= box.max_scroll_y - 1, not self.query_one("#all", Static).size.height
        notes = {a["id"]: feed.clean(a.get("notes"), 8_000).strip() for a in feed.agents(d)}
        out: list = [Text("Task", "bold"), Text(feed.clean(d.get("goal"), 1_500) + "\n")]
        out.append(Text("Agents do not talk to each other directly. The swarm hands the changes and notes of one on to the next.\n", MUTED))
        for m in d.get("messages", []):
            out.append(feed.message(d, m))
            if m["kind"] == "done" and notes.get(m["from"]):
                out.append(Padding(Markdown(notes[m["from"]], hyperlinks=False), (0, 2, 1, 8)))
        self.query_one("#all", Static).update(Group(*out))
        if low and not first:
            self.call_after_refresh(lambda: box.scroll_end(animate=False))

    def action_back(self) -> None:
        self.app.pop_screen()


# ---------------------------------------------------------------- the graph


class Canvas(Widget):
    """The picture; a click chooses a box, a click on the chosen one or on its +3 opens it, the wheel scrolls."""

    def __init__(self) -> None:
        super().__init__(id="canvas")
        self.rows: list[Strip] = []

    def render_line(self, y: int) -> Strip:
        return self.rows[y] if y < len(self.rows) else Strip.blank(self.size.width)

    def on_click(self, event: events.Click) -> None:
        self.screen.clicked(event.x, event.y)       # type: ignore[attr-defined]

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.screen.scrolled(-8 * event.shift, -3 * (not event.shift))      # type: ignore[attr-defined]

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.screen.scrolled(8 * event.shift, 3 * (not event.shift))        # type: ignore[attr-defined]

    def on_mouse_scroll_left(self) -> None:
        self.screen.scrolled(-4, 0)                 # type: ignore[attr-defined]

    def on_mouse_scroll_right(self) -> None:
        self.screen.scrolled(4, 0)                  # type: ignore[attr-defined]


class Graph(View):
    """Every swarm as a tree: its agents, who went on from whom, and their work. `job`: the swarm to start at."""
    BINDINGS = [*(Binding(k, f"go({x},{y})", show=False) for k, x, y in (("left", -1, 0), ("right", 1, 0), ("up", 0, -1), ("down", 0, 1))),
                Binding("enter", "enter", show=False), Binding("space", "fold", show=False),
                Binding("plus,equals_sign", "deeper(1)", show=False), Binding("minus", "deeper(-1)", show=False),
                Binding("a", "agents", show=False), Binding("m", "messages", show=False), Binding("r", "replay", show=False)]

    def __init__(self, job: str | None = None) -> None:
        super().__init__()
        self.chosen: str | None = job
        self.layout_, self.picture = graph.Layout(), graph.Picture()
        self.stale, self.free = True, False         # free: the person scrolled away from the chosen box
        self.seen: dict[str, set[str]] = {}         # the messages of each swarm that were on their way already
        self.now_shown: tuple[dict | None, dict[str, dict]] = None, {}
        self.again: tuple[str, float, float] | None = None      # a swarm that is shown once more: since when, how fast

    def compose(self) -> ComposeResult:
        yield Bar("graph")
        yield Canvas()
        yield Static(id="talk", markup=False)
        yield Static(id="about", markup=False)
        yield Static(id="keys", classes="keys")

    def on_mount(self) -> None:
        if self.chosen:
            self.app.opened[self.chosen] = True
        super().on_mount()
        self.set_interval(FRAME_S, self.frame)

    def on_resize(self) -> None:
        self.call_after_refresh(self.resized)

    def resized(self) -> None:
        if self.in_front() and self.query(Bar):         # it may have been left meanwhile
            self.draw()

    async def look(self) -> None:
        await self.app.load_world()
        w, here = self.app.world, self.node.job if self.node else ""
        await asyncio.gather(*(self.app.load_detail(s["job_id"]) for s in graph.shown(w)
                               if graph.is_open(s, w, self.app.opened) or s["job_id"] == here))

    def facts(self) -> tuple[dict | None, dict[str, dict]]:
        """What to show: how it is now, or how the swarm that is shown once more was at that time."""
        w, details = self.app.world, self.app.details
        if not self.again or not w:
            return w, details
        job, since, fast = self.again
        d, s = details.get(job), next((s for s in w["swarms"] if s["job_id"] == job), None)
        if not d or not s or not (span := replay.span(d)):
            self.again = None
            return w, details
        t = replay.later(span[0], (time.monotonic() - since) * fast)
        then, entry = replay.at(d, s, t)
        if t > replay.later(span[1], 4 * fast):         # its last message arrives first
            self.again = None
        return w | {"swarms": [entry if x is s else x for x in w["swarms"]]}, details | {job: then}

    def tell(self, details: dict[str, dict]) -> None:
        """Send what is new between the boxes on its way."""
        for job, d in details.items():
            if job not in self.layout_.nodes or "messages" not in d:
                continue
            said, first = d["messages"], job not in self.seen
            seen = self.seen.setdefault(job, set())
            fresh = [m for m in said if m["id"] not in seen]
            seen.update(m["id"] for m in said)
            if first:           # what was said before this view was opened is not news
                now = feed.when(d.get("now"))
                fresh = [m for m in fresh if d.get("state") != "closed" and now and (now - feed.when(m["at"])).total_seconds() < 3]
            who = feed.names(d)
            box = {None: job, "you": graph.ROOT} | {i: f"{job}/{i}" for i in who}
            for n, m in enumerate(fresh[-8:]):
                words = {"check": "passed" if m["good"] else "did not pass", "lost": "stopped", "result": "the result"}.get(m["kind"], feed.clean(m["text"], 60))
                a, b = box.get(m["from"], ""), box.get(m["to"], "")
                self.picture.send(self.layout_, a, b, who.get(m["from"], ("", RED if m["good"] is False else GREEN))[1], words, wait=n * 5)
                for i in m["of"][1:] if m["kind"] == "task" else []:       # the first one's changes come along the same line
                    self.picture.send(self.layout_, box.get(i, ""), b, who[i][1] if i in who else SAND, "notes", wait=n * 5 + 8)

    def draw(self) -> None:
        (w, details), bar, canvas = self.facts(), self.query_one(Bar), self.query_one(Canvas)
        self.now_shown = w, details
        if self.trouble or not w:
            bar.tell(Text(self.trouble or "Loading", AMBER))
        elif self.again:
            fast = self.again[2]
            bar.tell(Text(f"Replay of a finished swarm, {f'{fast:.0f} times as fast' if fast >= 1.5 else 'as fast as it was'} · r stops it", AMBER))
        elif w["swarms"]:
            busy = [s for s in w["swarms"] if s["state"] != "closed"]
            agents = sum(a["state"] == "running" for s in busy for a in s["agents"])
            bar.tell(f"{_s(w['total'], 'swarm')} · {_s(agents, 'agent')} working")
        else:
            bar.tell("No swarm yet. Go to the chat and say what to do.")
        if not w or not canvas.size.width:
            return
        self.picture.w, self.picture.h = canvas.size
        self.layout_.show(graph.tree(w, details, self.app.opened), self.picture.w)
        nodes = self.layout_.nodes
        if self.chosen not in nodes and nodes:
            up = (self.chosen or "").rpartition("/")[0]         # its branch was closed
            newest = w["swarms"][-1]["job_id"]
            self.chosen = up if up in nodes else self.app.job if self.app.job in nodes else newest
        if self.chosen in nodes and not self.free:
            self.picture.reveal(self.layout_, self.chosen)
        self.picture.hold(self.layout_)
        self.tell(details)
        self.say()
        self.stale = True

    def frame(self) -> None:
        if not self.in_front() or not (canvas := self.query_one(Canvas)).size.width or not self.picture.w:
            return
        if self.again and self.app.tick % 3 == 0:
            self.draw()
        moved = self.layout_.step() | self.picture.step()
        if moved or self.stale or any(n.busy for n in self.layout_.nodes.values()):
            self.stale = False
            canvas.rows = [Strip(r) for r in self.picture.draw(self.layout_, self.chosen, self.app.tick)]
            canvas.refresh()

    @property
    def node(self) -> graph.Node | None:
        return self.layout_.nodes.get(self.chosen or "")

    def say(self) -> None:
        """What the chosen box is, in full."""
        n, line = self.node, Text(no_wrap=True, overflow="ellipsis")
        world, details = self.now_shown
        d = details.get(n.job) if n else None
        a = next((a for a in feed.agents(d) if a["id"] == n.agent), None) if n and d else None
        s = next((s for s in world["swarms"] if n and s["job_id"] == n.job), None) if world else None
        self.talk(world, details, n)
        if n and n.kind == "swarm" and d:
            line = Text(" ".join(feed.clean(d.get("goal"), 1_200).split()))
        elif n and n.kind == "swarm" and s:
            line = swarm_row(s, s.get("now") or world["now"], 0)
        elif n and d and a and n.kind == "agent":
            who, runs, now = agent_lines(d, a, feed.agents(d).index(a))
            line = Text("  ").join([who, runs, *([from_] if (from_ := feed.given(d, a)) else [])]).append("\n").append_text(now)
            line.no_wrap, line.overflow = True, "ellipsis"
        elif n and a and n.kind == "work":
            last = next((s for s in reversed(a.get("steps") or []) if str(s["id"]) == n.step), None)
            if last:
                line = Text.assemble((feed.clean(a.get("name"), 40), "bold"), "  ", feed.step(last))
        self.query_one("#about", Static).update(line)
        enter = "enter shows all it did · " if n and n.kind in ("agent", "work") else ""
        keys = Text(f"arrows move · space opens and closes · {enter}m messages · {'r replay · ' if s and s['state'] == 'closed' or self.again else ''}+ − whole levels · ↑↓ tokens in, out · esc chat    ", MUTED, no_wrap=True, overflow="ellipsis")
        chats = [k.chat for k in self.layout_.nodes.values() if k.chat]
        if len(chats) > len(set(chats)):
            keys.append("┆", SAND).append(" same conversation", MUTED)
        self.query_one("#keys", Static).update(keys)

    def talk(self, world: dict | None, details: dict[str, dict], n: graph.Node | None) -> None:
        """The newest messages of the chosen swarm, in as many lines as the screen has to spare."""
        pane, room = self.query_one("#talk", Static), min(14, self.size.height // 5) if self.size.height >= 28 else 0
        pane.display, pane.styles.height = room > 0, max(room, 1)
        job = n.job if n and n.job else world["swarms"][-1]["job_id"] if world and world["swarms"] else ""
        if room and job:
            pane.update(messages(details.get(job), room - 1))

    def choose(self, node: str) -> None:
        if (new := self.layout_.nodes[node].job) and new not in self.app.details:
            self.wake.set()             # its messages have to be read
        self.chosen, self.stale, self.free = node, True, False
        self.picture.reveal(self.layout_, node)
        self.say()

    def clicked(self, x: int, y: int) -> None:
        if not (node := self.picture.at(x, y)):
            return
        bx, _, w, _ = self.picture.boxes[node]
        if x >= bx + w:
            self.choose(node)
            self.action_fold()
        elif node == self.chosen:
            self.action_enter()
        else:
            self.choose(node)

    def scrolled(self, dx: int, dy: int) -> None:
        if self.layout_.root:
            self.free = True
            self.picture.move(self.layout_, dx, dy)

    def action_go(self, x: int, y: int) -> None:
        if not (n := self.node):
            return
        if x > 0 and n.hidden:
            self.action_fold()
        else:
            self.choose(self.layout_.beside(n.id, x, y))

    def fold(self, nodes: list[graph.Node], opened: bool) -> None:
        self.app.opened.update({n.id: opened for n in nodes})
        self.free = False
        self.draw()
        self.wake.set()             # a swarm that opens has to be read in full

    def action_fold(self) -> None:
        if (n := self.node) and n.kind in ("swarm", "agent") and (n.hidden or n.kids):
            self.fold([n], bool(n.hidden))

    def action_deeper(self, by: int) -> None:
        """Open the next level of the branch, or close its last one."""
        if not (n := self.node):
            return
        if by > 0:
            self.fold([k for k in n.all() if k.hidden], True)
        else:
            open_ = [k for k in n.all() if k.kids and k.kind in ("swarm", "agent")]
            agents = [k for k in open_ if any(w.kind == "work" for w in k.kids)]
            self.fold(agents or open_, False)

    def action_enter(self) -> None:
        if not (n := self.node):
            return
        if n.kind == "swarm":
            self.app.job, self.app.agent = n.job, None if n.job != self.app.job else self.app.agent
            self.action_fold()
        elif n.agent:
            self.app.job, self.app.agent = n.job, n.agent
            self.app.push_screen(Panel(n.job, n.agent, n.step))

    def action_messages(self) -> None:
        job = self.node.job if self.node and self.node.job else self.app.world["swarms"][-1]["job_id"] if self.app.world and self.app.world["swarms"] else ""
        if job:
            self.app.push_screen(Talk(job))

    def action_replay(self) -> None:
        """Show a finished swarm once more, from its first message to its result."""
        d = self.app.details.get(self.node.job) if self.node else None
        if self.again:
            self.again = None
        elif d and d.get("state") == "closed" and replay.span(d):
            job = self.node.job             # type: ignore[union-attr]
            self.again = (job, time.monotonic(), replay.speed(d))
            self.seen[job], self.app.opened[job], self.chosen, self.free = set(), True, job, False
            for i in [i for i in self.app.opened if i.startswith(f"{job}/")]:
                del self.app.opened[i]          # agents open while they work
        self.picture.flights, self.picture.arrived = [], {}
        self.draw()

    def action_agents(self) -> None:
        if (n := self.node) and n.job:
            self.app.job, self.app.agent = n.job, n.agent or None
        self.app.show("agents")
