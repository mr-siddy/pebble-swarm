"""The other views next to the chat: Agents (swarms, their agents, their work, in three columns), one agent in full,
and Graph. All of it is read from swarmd again and again while a view is open."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

from rich.console import Group
from rich.markdown import Markdown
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

from swarm.tui import feed, graph, patches
from swarm.tui.client import ApiError
from swarm.tui.theme import AMBER, DOT, GREEN, MUTED, RED, SPINNER, TEAL, agent_colour

if TYPE_CHECKING:
    from swarm.tui.app import SwarmApp

LOOK_S, FRAME_S = 1.0, 0.1
STILL = 0.03            # when nothing moves further than this, the graph rests
VIEWS = (("chat", "Chat"), ("agents", "Agents"), ("graph", "Graph"))


class Bar(Static):
    """The names of the views, and what is going on in one line."""

    def __init__(self, here: str) -> None:
        super().__init__(classes="bar", markup=False)
        self.here = here

    def tell(self, facts: Text | str = "") -> None:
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
    """A screen that asks for its facts again every second while it is in front."""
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
                await asyncio.wait_for(self.wake.wait(), LOOK_S)
            except TimeoutError:
                pass

    async def look(self) -> None:
        raise NotImplementedError

    def draw(self) -> None:
        raise NotImplementedError

    def action_back(self) -> None:
        self.app.show("chat")


def ago(iso: str | None, now: str | None) -> str:
    then, today = feed.when(iso), feed.when(now) or datetime.now().astimezone()
    if then is None:
        return ""
    s = (today - then).total_seconds()
    return "just now" if s < 60 else f"{int(s // 60)}m ago" if s < 3600 else f"{int(s // 3600)}h ago" if s < 86400 else f"{int(s // 86400)}d ago"


def _s(n: int, what: str) -> str:
    return f"{n} {what}{'s' * (n != 1)}"


def swarm_row(s: dict, now: str, tick: int) -> Text:
    mark, colour, words = feed.standing(s)
    working = s["state"] != "closed"
    if working and s["agents"] and not any(a["state"] == "running" for a in s["agents"]):
        words = "checking the result"
    start, end = feed.when(s["created_at"]), feed.when(now)
    age = feed.took((end - start).total_seconds()) if working and start and end else ago(s.get("closed_at") or s["created_at"], now)
    return Text.assemble((SPINNER[tick % len(SPINNER)] if working else mark, colour), " ", feed.title(s["name"]), "\n",
                         (f"  {words}", colour), (f" · {_s(len(s['agents']), 'agent')} · {age}", MUTED), no_wrap=True, overflow="ellipsis")


def agent_row(d: dict, a: dict, nth: int, tick: int) -> Text:
    working = a["state"] == "running"
    words, colour = feed.verdict(d, a)
    steps = a.get("steps") or []
    out = Text.assemble((SPINNER[tick % len(SPINNER)] if working else DOT, agent_colour(nth)), " ",
                        (feed.clean(a.get("name") or "Agent", 40), f"bold {agent_colour(nth)}"), (f"  {feed.lasted(d, a)}", MUTED),
                        "\n  ", (" · ".join(x for x in (feed.program(d, a), feed.clean(a["source"], 60)) if x), MUTED), "\n  ",
                        no_wrap=True, overflow="ellipsis")
    return out.append_text(feed.step(steps[-1])) if working and steps else out.append(words, colour)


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
        self.column("team").fill([(a["id"], agent_row(d or {}, a, i, self.app.tick)) for i, a in enumerate(team)], self.app.agent)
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
            self.app.show("graph", inside=self.app.job)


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
                 _s(len(calls), "model call") if calls else "", f"built on {feed.clean(by.get('name'), 40)}'s changes" if by else ""]
        out = Text.assemble((f"{DOT} ", agent_colour(nth)), (feed.clean(a.get("name") or "Agent", 40), f"bold {agent_colour(nth)}"),
                            "  ", feed.verdict(d, a), "\n", ("  " + " · ".join(f for f in facts if f), MUTED), "\n")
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
            self.query_one(Bar).tell(Text("This agent has no changes to show", AMBER))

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


# ---------------------------------------------------------------- the graph


class Canvas(Widget):
    """The picture; a click chooses a node, a click on the chosen one enters it, the wheel zooms."""

    def __init__(self) -> None:
        super().__init__(id="canvas")
        self.rows: list[Strip] = []

    def render_line(self, y: int) -> Strip:
        return self.rows[y] if y < len(self.rows) else Strip.blank(self.size.width)

    def on_click(self, event: events.Click) -> None:
        self.screen.clicked(event.x, event.y)       # type: ignore[attr-defined]

    def on_mouse_scroll_up(self) -> None:
        self.screen.action_zoom(1)                  # type: ignore[attr-defined]

    def on_mouse_scroll_down(self) -> None:
        self.screen.action_zoom(-1)                 # type: ignore[attr-defined]


class Graph(View):
    """All swarms, or the inside of one."""
    BINDINGS = [*(Binding(k, f"go({x},{y})", show=False) for k, x, y in (("left", -1, 0), ("right", 1, 0), ("up", 0, -1), ("down", 0, 1))),
                Binding("enter", "enter", show=False), Binding("plus,equals_sign", "zoom(1)", show=False),
                Binding("minus", "zoom(-1)", show=False), Binding("a", "agents", show=False)]

    def __init__(self, inside: str | None = None) -> None:
        super().__init__()
        self.inside, self.chosen = inside, None
        self.layout_, self.picture = graph.Layout(), graph.Picture()
        self.stale = True

    def compose(self) -> ComposeResult:
        yield Bar("graph")
        yield Canvas()
        yield Static(id="about", markup=False)
        yield Static(id="keys", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.set_interval(FRAME_S, self.frame)

    def on_resize(self) -> None:
        self.stale = True

    async def look(self) -> None:
        if self.inside:
            await self.app.load_detail(self.inside)
        else:
            await self.app.load_world()

    def draw(self) -> None:
        """New facts: the nodes that are new come out of their parents."""
        w, d = self.app.world, self.app.details.get(self.inside or "")
        bar = self.query_one(Bar)
        if self.trouble or not (d if self.inside else w):
            bar.tell(Text(self.trouble or "Loading", AMBER))
        elif d and self.inside:
            self.layout_.show(*graph.of_swarm(self.inside, d))
            team = feed.agents(d)
            bar.tell(f"{feed.title(d.get('name'))} · {feed.standing(d)[2]} · {_s(len(team), 'agent')}")
        elif w:
            self.layout_.show(*graph.of_world(w))
            shown, busy = min(len(w["swarms"]), graph.SHOWN), sum(s["state"] != "closed" for s in w["swarms"])
            bar.tell((f"{_s(w['total'], 'swarm')}" if shown == w["total"] else f"the newest {shown} of {w['total']} swarms")
                     + f" · {busy} working" if shown else "No swarm yet. Go to the chat and say what to do.")
        if self.chosen not in self.layout_.nodes:
            here = self.inside or self.app.job
            self.chosen = here if here in self.layout_.nodes else next(reversed([n.id for n in self.layout_.roots]), None)
        self.say()
        self.stale = True

    def frame(self) -> None:
        if not self.in_front() or not (canvas := self.query_one(Canvas)).size.width:
            return
        layout, p = self.layout_, self.picture
        p.w, p.h = canvas.size
        layout.wide = max(0.5, min(4.0, p.w / (2 * p.h)))
        moved = layout.step() if layout.nodes else 0.0
        off = p.look(layout, self.chosen)
        if moved > STILL or off > 0.3 or self.stale or any(n.busy for n in layout.nodes.values()):
            self.stale = False
            canvas.rows = [Strip(r) for r in p.draw(layout, self.chosen, self.app.tick)]
            canvas.refresh()

    def say(self) -> None:
        """What the chosen node is, in words."""
        n, line = self.layout_.nodes.get(self.chosen or ""), Text(no_wrap=True, overflow="ellipsis")
        d = self.app.details.get(self.inside or "")
        w = self.app.world
        inside = bool(self.inside)
        if n and n.kind == "swarm":
            if d and inside:
                line.append(" ".join(feed.clean(d.get("goal"), 400).split()))
            elif w and (s := next((s for s in w["swarms"] if s["job_id"] == n.id), None)):
                line = swarm_row(s, w["now"], 0)
        elif n and n.kind == "agent":
            if d and inside and (a := self._agent(d, n.id)):
                line = agent_row(d, a, feed.agents(d).index(a), 0)
                parts = line.split("\n")
                line = Text("  ").join(parts[:2]).append("\n").append_text(parts[2])
                line.no_wrap, line.overflow = True, "ellipsis"
            elif w:
                s, a = next(((s, a) for s in w["swarms"] for a in s["agents"] if a["id"] == n.id), (None, None))
                if s and a:
                    state = {"running": "working", "lost": "stopped"}.get(a["state"], "finished")
                    line.append(n.label, f"bold {n.colour}").append(f"  {state} · {feed.clean(a['source'], 60)}\n", MUTED).append(f"in {feed.title(s['name'])}", MUTED)
        elif n and d:
            a = self._agent(d, n.parent or "")
            s = next((s for s in reversed(a.get("steps") or []) if n.id == f"{a['id']}/{s['kind']}/{s['text']}"), None) if a else None
            if a and s:
                line.append(feed.clean(a.get("name"), 40), "bold").append("  ").append_text(feed.step(s))
        self.query_one("#about", Static).update(line)
        keys = Text("arrows choose · enter opens · +− zoom · esc back · ", MUTED, no_wrap=True, overflow="ellipsis")
        legend = (("●", GREEN, "test passed"), ("○", RED, "failed"), ("●", MUTED, "read or ran"), ("●", "", "edited: its agent's colour")) \
            if inside else (("●", GREEN, "working"), ("✓", TEAL, "done"), ("✗", RED, "no result"), ("┄", MUTED, "same conversation"))
        for mark, colour, words in legend:
            keys.append(mark, colour).append(f" {words}  ", MUTED)
        self.query_one("#keys", Static).update(keys)

    @staticmethod
    def _agent(d: dict, agent: str) -> dict | None:
        return next((a for a in feed.agents(d) if a["id"] == agent), None)

    def choose(self, node: str) -> None:
        self.chosen, self.stale = node, True
        self.say()

    def clicked(self, x: int, y: int) -> None:
        if node := self.picture.at(self.layout_, x, y):
            self.action_enter() if node == self.chosen else self.choose(node)

    def action_go(self, x: int, y: int) -> None:
        if self.chosen in self.layout_.nodes:
            self.choose(self.layout_.towards(self.chosen, x, y))

    def action_zoom(self, by: int) -> None:
        self.picture.zoom = min(max(self.picture.zoom * (1.25 if by > 0 else 0.8), 1.0), 8.0)
        self.stale = True

    def action_enter(self) -> None:
        if not (n := self.layout_.nodes.get(self.chosen or "")):
            return
        if n.kind == "swarm":
            self.app.job, self.app.agent = n.id, None if n.id != self.app.job else self.app.agent
            self.app.show("agents") if self.inside else self.app.push_screen(Graph(n.id))
            return
        agent = n.parent if n.kind == "step" else n.id
        job = self.inside or n.parent
        step = None
        if n.kind == "step" and (a := self._agent(self.app.details.get(job or "") or {}, agent or "")):
            step = next((str(s["id"]) for s in reversed(a["steps"]) if n.id == f"{a['id']}/{s['kind']}/{s['text']}"), None)
        if job and agent:
            self.app.job, self.app.agent = job, agent
            self.app.push_screen(Panel(job, agent, step))

    def action_agents(self) -> None:
        if self.inside:
            self.app.job = self.inside
        elif (n := self.layout_.nodes.get(self.chosen or "")):
            self.app.job, self.app.agent = (n.parent, n.id) if n.parent else (n.id, None)
        self.app.show("agents")

    def action_back(self) -> None:
        if self.inside and isinstance(self.app.screen_stack[-2], Graph):
            self.app.pop_screen()
        elif self.inside:
            self.app.show("graph")
        else:
            self.app.show("chat")
