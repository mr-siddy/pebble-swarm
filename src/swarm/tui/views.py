"""The other views next to the chat: Agents (swarms, their agents, and the terminal of one, in three columns), one agent's
page, where a person can write to it, and Graph, a picture of all of them. All of it is read from swarmd again and again while a
view is open."""
from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING
from uuid import uuid4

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
from textual.widgets import OptionList, Static, TextArea
from textual.widgets.option_list import Option

from swarm.names import HELPERS, ORCHESTRATOR
from swarm.tui import feed, graph, replay
from swarm.tui.client import ApiError
from swarm.tui.attach import AttachError
from swarm.tui.prompt import Prompt
from swarm.tui.side import KEY, Files, Split, link
from swarm.tui.terminal import Terminal, head, stay_at_end
from swarm.tui.theme import AMBER, DOT, GREEN, MUTED, PROMPT, RED, SAND, SPINNER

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
    BINDINGS = [Binding("escape", "back", show=False), Binding("tab", "next_view", show=False, priority=True)]

    def __init__(self) -> None:
        super().__init__()
        self.wake, self.trouble = asyncio.Event(), ""

    def on_mount(self) -> None:
        self.watch_swarmd()

    def in_front(self) -> bool:
        """Not Textual's is_current, which also counts screens behind a see-through one."""
        return self.app.is_running and self.app.screen_stack[-1:] == [self]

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

    def action_next_view(self) -> None:
        self.app.turn(1)


def _s(n: int, what: str) -> str:
    return f"{n} {what}{'s' * (n != 1)}"


def swarm_row(s: dict, now: str, tick: int, details: dict[str, dict] | None = None) -> Text:
    (mark, colour, words), working, age = feed.doing(s), s["state"] != "closed", feed.age(s, now)
    team = _s(n, "agent") if (n := len(feed.counted(feed.focus(s, details)[0]))) else "no agents yet"
    return Text.assemble((SPINNER[tick % len(SPINNER)] if working else mark, colour), " ", (feed.project(s), "bold"), "\n",
                         (f"  {words}", colour), (f" · {team} · {age}", MUTED), no_wrap=True, overflow="ellipsis")


def agent_lines(d: dict, a: dict, tick: int = 0) -> list[Text]:
    """Who an agent is, what runs it, and what it does now or what became of it."""
    working, colour = feed.busy(a), feed.tint(a.get("name"))
    words, tone = feed.verdict(d, a)
    steps, version = a.get("steps") or [], feed.clean((a.get("vitals") or {}).get("program"), 40)
    runs = " ".join(x for x in (feed.program(d, a), version) if x)
    why = feed.reason(d, a)
    if a["role"] == "route" and a["state"] == "succeeded":
        words, tone = "ready for your next message" if d.get("state") == "closed" else "has given out the work", MUTED
    return [Text.assemble((SPINNER[tick % len(SPINNER)] if working else DOT, colour), " ",
                          (feed.clean(a.get("name") or "Agent", 40), f"bold {colour}"), (f"  {feed.lasted(d, a)}", MUTED)),
            Text(" · ".join(x for x in (runs, feed.clean(a["source"], 60)) if x), MUTED),
            feed.step(steps[-1]) if a["state"] == "running" and a["role"] != "reply" and steps else Text(f"{words}: {why}" if why else words, tone)]


def agent_row(d: dict, a: dict, tick: int, full: bool = True, earlier: bool = False) -> Text:
    who, runs, now = agent_lines(d, a, tick)
    if earlier:             # it is here only for what it says to the others
        who, now, full = Text.assemble(who[:2], (who.plain[2:], MUTED), ("  earlier agent", MUTED)), Text(now.plain, MUTED), False
    from_ = feed.given(d, a)
    lines = [runs, *([Text.assemble(("checks  " if feed.checks(d, a) else "went on ", MUTED), from_)] if from_ else []),
             *feed.stats(d, a, feed.tint(a.get("name"))), now] if full else [runs, now]
    out = Text("\n  ").join([who, *lines])
    if full:
        out.append("\n")
    out.no_wrap, out.overflow = True, "ellipsis"
    return out


def old_rows(d: dict | None, old: list[dict]) -> list[tuple[str, Text]]:
    """The earlier agents, each in one line, under each other."""
    full = {a["id"]: a for a in feed.agents(d)} if d else {}
    parts = [agent_lines(d, full[a["id"]]) if d and a["id"] in full else
             [Text(f"{DOT} {feed.clean(a['name'], 40)}", f"bold {feed.tint(a['name'])}"), Text(feed.clean(a["source"], 60), MUTED), Text()] for a in old]
    wide = [max((p[i].cell_len for p in parts), default=0) for i in (0, 1)]
    for p in parts:
        for i in (0, 1):
            p[i].pad_right(wide[i] - p[i].cell_len)
    return [(a["id"], Text("   ", no_wrap=True, overflow="ellipsis").join(p)) for a, p in zip(old, parts)]


# ---------------------------------------------------------------- the agent view


class Column(OptionList):
    """A list whose rows change while it is looked at: the chosen row stays chosen."""

    def __init__(self, id: str) -> None:
        super().__init__(id=id, markup=False)
        self.ids: list[str] = []
        self.rows: list[Text] = []
        self.filling = False

    def on_focus(self) -> None:
        if self.chosen:             # another list may have had the choice
            self.screen.moved(self, self.chosen)        # type: ignore[attr-defined]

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


class Earlier(Vertical):
    """The agents whose work is over, in one line at the bottom. `e` or a click opens it to a list."""

    def __init__(self) -> None:
        super().__init__(id="earlier")
        self.open = False
        self.ids: list[str] = []

    def compose(self) -> ComposeResult:
        yield Static(id="earlier-line", markup=False)
        yield Column("old")

    @property
    def rows(self) -> Column:
        return self.query_one(Column)

    def show(self, s: dict | None, details: dict[str, dict], chosen: str | None) -> None:
        old, d = feed.focus(s, details)[2] if s else [], feed.whole(s, details) if s else None
        self.ids = [a["id"] for a in old]
        self.open = self.open and bool(old)
        self.display, self.rows.display = bool(old), self.open
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{'▾' if self.open else '▸'} {_s(len(old), 'earlier agent')}", "bold").append(f"  e {'closes' if self.open else 'opens'} ", MUTED)
        for a in [] if self.open else old:
            line.append(f"  {DOT} ", feed.tint(a["name"])).append(feed.clean(a["name"], 40), MUTED)
        self.query_one("#earlier-line", Static).update(line)
        if self.open:
            self.rows.fill(old_rows(d, old), chosen)

    def on_click(self, event: events.Click) -> None:
        if event.widget is not self.rows:
            self.screen.action_earlier()            # type: ignore[attr-defined]


class Agents(View):
    BINDINGS = [Binding("e", "earlier", show=False), Binding("left", "column(-1)", show=False), Binding("right", "column(1)", show=False),
                Binding("enter", "open", show=False), Binding("g", "graph", show=False), Binding("m", "model", show=False),
                Binding("f", "files", show=False)]

    def compose(self) -> ComposeResult:
        yield Bar("agents")
        with Horizontal(id="columns"):
            for box, title, rows in (("one", "Swarms", "swarms"), ("two", "Agents", "team")):
                with Vertical(id=box):
                    yield Static(Text(title, "bold"), id=f"{rows}-title", markup=False)
                    yield Column(rows)
            with Vertical(id="three"):
                yield Static(Text("Terminal", "bold"), id="terminal-title", markup=False)
                yield Terminal(id="terminal")
        yield Earlier()
        yield Static("↑↓ choose · ←→ column · enter opens the agent, to write to it · f its files · m its model · g graph · e earlier agents · tab next view · esc chat", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one("#team").focus()
        self.set_interval(FRAME_S, self.spin)

    def column(self, name: str) -> Column:
        return self.query_one(f"#{name}", Column)

    def swarm(self) -> dict | None:
        return next((s for s in self.app.world["swarms"] if s["id"] == self.app.project), None) if self.app.world else None

    def parts(self) -> tuple[list[dict], list[dict], list[dict]]:
        return feed.focus(s, self.app.details) if (s := self.swarm()) else ([], [], [])

    def usual(self) -> str | None:
        """Whom to look at first: who works, else the orchestrator."""
        now, beside, old = self.parts()
        return next((a["id"] for a in reversed(now) if a["state"] == "running"), next((a["id"] for a in [*now, *beside, *old]), None))

    async def look(self) -> None:
        await self.app.load_world()
        swarms = self.app.world["swarms"]
        if swarms and not self.swarm():
            self.app.project = next((s for s in reversed(swarms) if s["state"] != "closed"), swarms[-1])["id"]
        if s := self.swarm():
            await self.app.load_swarm(s["id"])
            if not self.in_front():             # it was left meanwhile: its boxes are gone, and the choice is another view's
                return
            now, beside, old = self.parts()
            if s["agents"] and self.app.agent not in [a["id"] for a in now + beside + (old if self.query_one(Earlier).open else [])]:
                self.app.agent = self.usual()
            if s["agents"] and self.app.agent:
                await self.app.load_agent(self.app.agent)

    def spin(self) -> None:
        if self.in_front() and self.app.world and any(s["state"] != "closed" for s in self.app.world["swarms"]):
            self.draw()

    def draw(self) -> None:
        w, bar = self.app.world, self.query_one(Bar)
        if not w:
            return bar.tell(Text(self.trouble or "Loading", AMBER))
        bar.tell(Text(self.trouble, AMBER) if self.trouble else at_work(w))
        self.column("swarms").fill([(s["id"], swarm_row(s, w["now"], self.app.tick, self.app.details)) for s in reversed(w["swarms"])], self.app.project)
        s = self.swarm()
        d = feed.whole(s, self.app.details) if s else None
        full = {a["id"]: a for a in feed.agents(d)} if d else {}
        now, beside, _ = self.parts()
        team, guests = [full[a["id"]] for a in now + beside if a["id"] in full], {a["id"] for a in beside}
        self.query_one(Earlier).show(s, self.app.details, self.app.agent)
        rows = [(a["id"], agent_row(d or {}, a, self.app.tick, earlier=a["id"] in guests)) for a in team]
        column = self.column("team")
        if sum(len(text.split("\n", allow_blank=True)) for _, text in rows) > column.size.height > 0:        # then only the chosen one in full
            rows = [(k, text if k == self.app.agent else agent_row(d or {}, a, self.app.tick, full=False, earlier=k in guests)) for (k, text), a in zip(rows, team)]
        column.fill(rows, self.app.agent)
        person = self.app.people.get(self.app.agent or "") if team else None
        title = Text("Terminal", "bold")
        if person:
            title = Text.assemble((feed.clean(person["name"], 40), f"bold {feed.tint(person['name'])}"),
                                  ("  its terminal, enter to write to it" if person["can_talk"] else "  its terminal", MUTED))
        self.query_one("#terminal-title", Static).update(title)
        self.query_one(Terminal).show(person, self.app.tick, self.app.everything, empty="" if not s else "Loading" if team or not d else
                                      "Getting the swarm ready" if s["state"] != "closed" else "No agent worked on this")

    def moved(self, column: Column, chosen: str) -> None:
        if column.id == "swarms" and chosen != self.app.project:
            self.app.project, self.app.agent = chosen, None
        elif column.id in ("team", "old") and chosen != self.app.agent:
            self.app.agent = chosen
        else:
            return
        self.wake.set()
        self.draw()

    @on(OptionList.OptionSelected)
    def entered(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "swarms":
            self.column("team").focus()
        else:
            self.action_open()

    def action_open(self) -> None:
        if self.app.agent:
            self.app.push_screen(Panel(self.app.agent))

    def action_files(self) -> None:
        if self.app.agent:
            self.app.push_screen(Panel(self.app.agent, files=True))

    def action_model(self) -> None:
        s = self.swarm()
        a = next((a for a in s["agents"] if a["id"] == self.app.agent), None) if s else None
        if a and a["role"] in HELPERS:
            self.query_one(Bar).hint("This one is no agent of the team, so its model cannot be chosen")
        elif not s or not a or not s["chat_id"] or a.get("retired"):
            self.query_one(Bar).hint("This agent gets no more work, so its model cannot be chosen")
        else:
            self.app.pick_model(s["chat_id"], a["id"])

    def action_column(self, by: int) -> None:
        places: list[Widget] = [self.column("swarms"), self.column("old" if self.column("old").has_focus else "team"), self.query_one(Terminal)]
        here = next((i for i, w in enumerate(places) if w.has_focus), 1)
        places[min(max(here + by, 0), 2)].focus()

    def action_earlier(self) -> None:
        """Open the earlier agents, at the last that worked; or go back to those of now."""
        bar = self.query_one(Earlier)
        if not bar.ids:
            return self.query_one(Bar).hint("There are no earlier agents")
        bar.open = not bar.open
        self.app.agent = bar.ids[0] if bar.open else self.usual()
        self.draw()
        self.column("old" if bar.open else "team").focus()
        self.wake.set()

    def action_back(self) -> None:
        self.action_earlier() if self.query_one(Earlier).open else super().action_back()

    def action_graph(self) -> None:
        if self.app.project:
            self.app.show("graph", self.app.project)


def at_work(w: dict) -> str:
    n = sum(a["state"] == "running" and a["role"] not in HELPERS for s in w["swarms"] for a in s["agents"])
    return f"{_s(w['total'], 'swarm')} · {_s(n, 'agent')} working" if w["swarms"] else "No swarm yet. Go to the chat and say what to do."


# ---------------------------------------------------------------- one agent


class AgentPrompt(Prompt):
    """While it is empty, the arrows look at the agent's work or go to the next agent."""

    def taken(self, key: str) -> bool:
        return super().taken(key) or not self.text and self.screen.action_look_at(key)        # type: ignore[attr-defined]

    def tell(self, words: str) -> None:
        self.screen.query_one(Bar).hint(words)


class Panel(View):
    """One agent: its terminal, and a line to write to it. What is written reaches it while it works; if it does not work,
    it is its next task. `step`: what to look at first."""
    BINDINGS = [Binding("ctrl+d", "diff", show=False, priority=True),
                *(Binding(k, f"look_at('{k}')", show=False) for k in ("up", "down", "pageup", "pagedown", "home", "end", "left", "right", "enter"))]

    def __init__(self, agent: str, step: str | None = None, files: bool = False) -> None:
        super().__init__()
        self.agent, self.step, self.with_files = agent, step, files
        self.sent: list[dict] = []          # written here, and not yet told by swarmd

    def compose(self) -> ComposeResult:
        yield Bar("agents")
        yield Static(id="who", markup=False)
        with Split():
            yield Terminal(classes="beside", can_focus=False)
            yield Files(self.with_files)
        with Horizontal(id="tell"):
            yield Static(PROMPT)
            yield AgentPrompt(id="to-agent")
        yield OptionList(id="menu")
        yield Static(id="keys", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one("#menu").can_focus = False
        self.query_one(AgentPrompt).focus()
        self.set_interval(FRAME_S, self.spin)

    @on(TextArea.Changed)
    def typed(self, event: TextArea.Changed) -> None:
        event.stop()
        prompt = self.query_one(AgentPrompt)
        prompt.offer(self.app.files_for(prompt))

    @on(OptionList.OptionSelected, "#menu")
    def clicked(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.query_one(AgentPrompt).take(send=True)

    def action_next_view(self) -> None:
        if not self.query_one(AgentPrompt).taken("tab"):
            super().action_next_view()

    def action_look_at(self, key: str) -> bool:
        """Whether the key looks at the agent's files or work, or goes to the next agent."""
        if self.files.display and self.files.key(key):
            return True
        t = self.query_one(Terminal)
        go = {"up": t.scroll_up, "down": t.scroll_down, "pageup": t.scroll_page_up, "pagedown": t.scroll_page_down, "home": t.scroll_home, "end": t.scroll_end}
        if key in go:
            go[key](animate=False)
        elif key in ("left", "right"):
            self.other(-1 if key == "left" else 1)
        return key in go or key in ("left", "right")

    @property
    def files(self) -> Files:
        return self.query_one(Files)

    def action_side(self) -> None:
        self.files.toggle()
        self.looked_at_files()

    def action_file_list(self) -> None:
        self.files.choose(None)

    def looked_at_files(self) -> None:
        """Something else of the files is to be shown."""
        self.draw()
        self.wake.set()

    @property
    def person(self) -> dict | None:
        return self.app.people.get(self.agent)

    async def look(self) -> None:
        await self.app.load_agent(self.agent)
        known = {m["id"] for m in self.person["messages"]} if self.person else set()
        self.sent = [m for m in self.sent if m["id"] not in known]
        if self.person and self.query(Files):
            await self.files.look(self.person, self.app.client)

    def spin(self) -> None:
        if self.in_front() and self.person and self.person["working"]:
            self.draw()

    def draw(self) -> None:
        d, bar = self.person, self.query_one(Bar)
        if not d:
            return bar.tell(Text(self.trouble or "Loading", AMBER))
        bar.tell(Text(self.trouble, AMBER) if self.trouble else feed.clean(d["project"], 60))
        colour, turn = feed.tint(d["name"]), d["turns"][-1] if d["turns"] else None
        self.query_one("#who", Static).update(head(d, colour, feed.stats({}, turn, colour) if turn else []))
        self.query_one(Terminal).show(d | {"messages": d["messages"] + self.sent}, self.app.tick, self.app.everything, self.step)
        prompt, name = self.query_one(AgentPrompt), feed.clean(d["name"], 40)
        prompt.placeholder = f"Tell {name} something: it hears you while it works" if d["working"] else f"Give {name} something to do, or ask it"
        self.query_one("#tell").display = d["can_talk"]
        self.files.show(name)
        n = len(self.files.files or []) + self.files.more
        keys = Text(no_wrap=True, overflow="ellipsis").append_text(link(f"{KEY} {'closes ' if self.files.display else ''}files", "screen.side", SAND))
        keys.append(f" {n}" if n else "", GREEN)
        keys.append((" · enter sends" if d["can_talk"] else f" · {name} takes no messages{'' if turn and turn['role'] in HELPERS else ' any more'}") +
                    " · ↑↓ scroll · ←→ other agents · ctrl+d its changes · ctrl+o everything · esc back", MUTED)
        self.query_one("#keys", Static).update(keys)

    @on(Prompt.Sent)
    async def write(self, event: Prompt.Sent) -> None:
        event.stop()
        d, prompt = self.person, self.query_one(AgentPrompt)
        if not d or not d["can_talk"]:
            return
        prompt.remember(event.text)
        if event.text in ("/diff", "/stop"):
            self.action_diff() if event.text == "/diff" else await self.stop_round(d)
            return
        if re.fullmatch(r"/[a-z]+( .*)?", event.text):
            self.query_one(Bar).hint("Here you can type /diff and /stop. The other commands work in the chat")
            return
        body = {"text": event.text, "message_id": str(uuid4()), "to": d["id"] if d["kind"] == "worker" else None, "sources": self.app.chosen or None}
        try:
            if files := await self.app.gather(event.text):
                body["files"] = files
            r = await self.app.client.post(f"/chats/{d['chat_id']}/messages", body)
        except (ApiError, AttachError) as e:
            prompt.fill(event.text)         # nothing is lost
            self.query_one(Bar).hint(feed.clean(e, 200))
            return
        self.sent.append({"id": r["message_id"], "text": event.text, "state": r["state"], "job_id": r["job_id"], "attempt_id": None, "facts": {}, "files": files,
                          "told_at": None, "at": "~"})
        self.step = None
        self.draw()
        self.wake.set()

    async def stop_round(self, d: dict) -> None:
        """What the swarm does now, this agent's work included."""
        if not d["working"]:
            self.query_one(Bar).hint(f"{feed.clean(d['name'], 40)} is not working")
            return
        try:
            await self.app.client.post(f"/jobs/{d['turns'][-1]['job_id']}/cancel")
            self.query_one(Bar).hint("Stopping the swarm")
        except ApiError as e:
            self.query_one(Bar).hint(feed.clean(e, 200))

    def other(self, by: int) -> None:
        swarms = self.app.world["swarms"] if self.app.world else []
        team = next((ids for s in swarms if self.agent in (ids := [a["id"] for part in feed.focus(s, self.app.details) for a in part])), [])
        if team and (nth := min(max(team.index(self.agent) + by, 0), len(team) - 1)) != team.index(self.agent):
            self.app.agent = team[nth]
            self.app.switch_screen(Panel(team[nth], files=self.files.display))

    @work(group="diff", exclusive=True)
    async def action_diff(self) -> None:
        turn = next((t for t in reversed(self.person["turns"]) if t["patch_digest"]), None) if self.person else None
        if turn is None:
            self.query_one(Bar).hint("This agent has no changes to show")
            return
        try:
            self.app.push_screen(DiffScreen(await self.app.client.patch(turn["job_id"], turn["patch_digest"])))
        except ApiError as e:
            self.query_one(Bar).hint(feed.clean(e, 200))

    def action_back(self) -> None:
        if self.query_one("#menu").display:
            self.query_one(AgentPrompt).offer([])
        elif self.files.display:
            self.action_side()
        else:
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

    def __init__(self, project: str) -> None:
        super().__init__()
        self.project, self.told = project, ""

    def compose(self) -> ComposeResult:
        yield Bar("graph")
        with VerticalScroll():
            yield Static(id="all", markup=False)
        yield Static("↑↓ scroll · tab next view · esc back", classes="keys")

    def on_mount(self) -> None:
        super().on_mount()
        self.query_one(VerticalScroll).focus()

    async def look(self) -> None:
        await self.app.load_world()
        await self.app.load_swarm(self.project)

    def draw(self) -> None:
        s = next((s for s in self.app.world["swarms"] if s["id"] == self.project), None) if self.app.world else None
        d, bar = feed.whole(s, self.app.details) if s else None, self.query_one(Bar)
        if self.trouble or not s or not d:
            return bar.tell(Text(self.trouble or "Loading", AMBER))
        bar.tell(feed.project(s))
        told = str([(m["id"], m["good"]) for m in d.get("messages", [])]) + d["state"]
        if told == self.told:
            return
        self.told, box = told, self.query_one(VerticalScroll)
        if self.query_one("#all", Static).size.height:          # it opens at its beginning
            stay_at_end(box)
        notes = {a["id"]: feed.clean(a.get("notes"), 8_000).strip() for a in feed.agents(d)}
        out: list = [Text("The orchestrator gives the agents their tasks. The swarm hands the changes and notes of one on to the next, and agents write to each other.\n", MUTED)]
        for m in d.get("messages", []):
            out.append(feed.message(d, m))
            if m["kind"] == "done" and notes.get(m["from"]):
                out.append(Padding(Markdown(notes[m["from"]], hyperlinks=False), (0, 2, 1, 8)))
        self.query_one("#all", Static).update(Group(*out))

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
    """Every swarm with its agents, what they have to do with each other, and their work. `project`: the swarm to start at."""
    BINDINGS = [*(Binding(k, f"go({x},{y})", show=False) for k, x, y in (("left", -1, 0), ("right", 1, 0), ("up", 0, -1), ("down", 0, 1))),
                Binding("enter", "enter", show=False), Binding("space", "fold", show=False),
                Binding("plus,equals_sign", "deeper(1)", show=False), Binding("minus", "deeper(-1)", show=False),
                Binding("e", "earlier", show=False), Binding("a", "agents", show=False), Binding("m", "messages", show=False), Binding("r", "replay", show=False)]

    def __init__(self, project: str | None = None) -> None:
        super().__init__()
        self.chosen: str | None = project
        self.layout_, self.picture = graph.Layout(), graph.Picture()
        self.old: str | None = None                 # the chosen one of the earlier agents
        self.stale, self.free = True, False         # free: the person scrolled away from the chosen box
        self.seen: dict[str, set[str]] = {}         # the messages of each swarm that were on their way already
        self.now_shown: tuple[dict | None, dict[str, dict]] = None, {}
        self.again: tuple[str, float, float] | None = None      # a swarm that is shown once more: since when, how fast

    def compose(self) -> ComposeResult:
        yield Bar("graph")
        yield Canvas()
        yield Earlier()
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
        w, here = self.app.world, self.node.swarm if self.node else ""
        await asyncio.gather(*(self.app.load_swarm(s["id"]) for s in graph.shown(w)
                               if graph.is_open(s, w, self.app.opened) or s["id"] == here))

    def facts(self) -> tuple[dict | None, dict[str, dict]]:
        """What to show: how it is now, or how the round that is shown once more was at that time."""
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

    def tell(self, swarms: list[dict], details: dict[str, dict]) -> None:
        """Send what is new between the boxes on its way."""
        for s in swarms:
            if (job := s["id"]) not in self.layout_.nodes or not (d := feed.whole(s, details)):
                continue
            said, first = d["messages"], job not in self.seen
            seen = self.seen.setdefault(job, set())
            fresh = [m for m in said if m["id"] not in seen]
            seen.update(m["id"] for m in said)
            if first:           # what was said before this view was opened is not news
                now = feed.when(d.get("now"))
                fresh = [m for m in fresh if d.get("state") != "closed" and now and (now - feed.when(m["at"])).total_seconds() < 3]
            who = feed.names(d)
            box = {None: job, "you": graph.ROOT} | {i: job if who[i][0] == ORCHESTRATOR else f"{job}/{i}" for i in who}
            for n, m in enumerate(fresh[-8:]):
                words = {"check": "passed" if m["good"] else "did not pass", "lost": "stopped", "result": "the result", "answer": "the answer", **dict.fromkeys(feed.TALK, "")}.get(m["kind"], feed.clean(m["text"], 60))
                a, b = box.get(m["from"], ""), box.get(m["to"], "")
                self.picture.send(self.layout_, a, b, who.get(m["from"], ("", RED if m["good"] is False else GREEN))[1], words, wait=n * 5)
                for i in m["of"] if m["kind"] == "task" else []:       # whose changes and notes come along
                    self.picture.send(self.layout_, box.get(i, ""), b, who[i][1] if i in who else SAND, "notes", wait=n * 5 + 8)

    def draw(self) -> None:
        (w, details), bar, canvas = self.facts(), self.query_one(Bar), self.query_one(Canvas)
        self.now_shown = w, details
        if self.trouble or not w:
            bar.tell(Text(self.trouble or "Loading", AMBER))
        elif self.again:
            fast = self.again[2]
            bar.tell(Text(f"Replay of the latest round, {f'{fast:.0f} times as fast' if fast >= 1.5 else 'as fast as it was'} · r stops it", AMBER))
        else:
            bar.tell(at_work(w))
        if not w or not canvas.size.width:
            return
        self.picture.w, self.picture.h = canvas.size
        self.layout_.show(graph.tree(w, details, self.app.opened), self.picture.w)
        nodes = self.layout_.nodes
        if self.chosen not in nodes and nodes:
            up = (self.chosen or "").rpartition("/")[0]         # its branch was closed
            newest = w["swarms"][-1]["id"]
            self.chosen = up if up in nodes else self.app.project if self.app.project in nodes else newest
        if self.chosen in nodes and not self.free:
            self.picture.reveal(self.layout_, self.chosen)
        self.picture.hold(self.layout_)
        self.tell(w["swarms"], details)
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
        s = next((s for s in world["swarms"] if n and s["id"] == n.swarm), None) if world else None
        d = feed.whole(s, details) if s else None
        a = next((a for a in feed.agents(d) if a["id"] == n.agent), None) if n and d else None
        here = s or (world["swarms"][-1] if world and world["swarms"] else None)
        self.query_one(Earlier).show(here, details, self.old)
        said = feed.talk(here, details, feed.whole(here, details)) if here else []
        wide = max(20, self.size.width - 4)
        more = max((-(-(len(m["text"]) + 40) // wide) for m in said), default=1) - 1       # lines for the longest one, and who wrote it
        more = min(more, max(0, (self.size.height - 20) // 4))
        self.query_one("#about").styles.height = 3 + more
        self.talk(here, details, more)
        if n and n.kind == "swarm" and d:
            line = Text(" ".join(feed.clean(d.get("goal"), 1_200).split()))
        elif n and n.kind == "swarm" and s:
            line = swarm_row(s, s.get("now") or world["now"], 0, details)
        elif n and d and a and n.kind == "agent":
            who, runs, now = agent_lines(d, a)
            line = Text("  ").join([who, runs, *([from_] if (from_ := feed.given(d, a)) else [])]).append("\n").append_text(now)
            line.no_wrap, line.overflow = True, "ellipsis"
        elif n and a and n.kind == "work":
            last = next((s for s in reversed(a.get("steps") or []) if str(s["id"]) == n.step), None)
            if last:
                line = Text.assemble((feed.clean(a.get("name"), 40), "bold"), "  ", feed.step(last))
        if n and d and n.agent and n.kind != "work" and (mine := [m for m in said if n.agent in (m["from"], m["to"])]):
            head = line.split("\n")
            line = Text("  ").join(head)
            line.truncate(wide, overflow="ellipsis")
            line = Text("\n").join([line, feed.message(d, mine[-1])])
            line.no_wrap, line.overflow = False, "fold"
        self.query_one("#about", Static).update(line)
        enter = "enter opens its terminal · " if n and n.agent else ""
        old = "e earlier agents · " if self.query_one(Earlier).ids else ""
        again = "r replay · " if s and s["state"] == "closed" or self.again else ""
        keys = Text(f"arrows move · space opens and closes · {enter}{old}m messages · {again}+ − whole levels · esc chat · ↑↓ tokens in, out",
                    MUTED, no_wrap=True, overflow="ellipsis")
        self.query_one("#keys", Static).update(keys)

    def talk(self, s: dict | None, details: dict[str, dict], less: int = 0) -> None:
        """The newest messages of the chosen swarm, in as many lines as the screen has to spare."""
        pane, room = self.query_one("#talk", Static), max(4, min(14, self.size.height // 5) - less) if self.size.height >= 28 else 0
        pane.display, pane.styles.height = room > 0, max(room, 1)
        if room and s:
            pane.update(messages(feed.whole(s, details), room - 1))

    def choose(self, node: str) -> None:
        if (n := self.node) is None or self.layout_.nodes[node].swarm != n.swarm:
            self.wake.set()             # its messages have to be read
        self.chosen, self.stale, self.free = node, True, False
        self.picture.reveal(self.layout_, node)
        self.say()

    def clicked(self, x: int, y: int) -> None:
        if not (node := self.picture.at(x, y, self.layout_)):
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
        if n.agent:
            self.app.project, self.app.agent = n.swarm, n.agent
            self.app.push_screen(Panel(n.agent, n.step))
        elif n.kind == "swarm":
            self.action_fold()

    def moved(self, _: Column, chosen: str) -> None:
        self.old = chosen

    @on(OptionList.OptionSelected)
    def entered(self) -> None:
        if self.old:
            self.app.agent = self.old
            self.app.push_screen(Panel(self.old))

    def action_earlier(self) -> None:
        bar = self.query_one(Earlier)
        if not bar.ids:
            return self.query_one(Bar).hint("There are no earlier agents")
        bar.open, self.old = not bar.open, None
        self.say()
        self.set_focus(bar.rows if bar.open else None)

    def action_back(self) -> None:
        self.action_earlier() if self.query_one(Earlier).open else super().action_back()

    def action_messages(self) -> None:
        swarms = self.app.world["swarms"] if self.app.world else []
        if project := (self.node.swarm if self.node else "") or (swarms[-1]["id"] if swarms else ""):
            self.app.push_screen(Talk(project))

    def action_replay(self) -> None:
        """Show the latest round of a swarm once more, from its first message to its result."""
        s = next((s for s in self.app.world["swarms"] if self.node and s["id"] == self.node.swarm), None) if self.app.world else None
        d = self.app.details.get(s["job_id"]) if s else None
        if self.again:
            self.again = None
        elif d and d.get("state") == "closed" and replay.span(d):
            job, latest = s["id"], s["job_id"]          # type: ignore[index]
            self.again = (latest, time.monotonic(), replay.speed(d))
            self.seen[job] = {m for m in self.seen.get(job, ()) if not m.startswith(f"{latest}/")}      # they are on their way again
            self.app.opened[job], self.chosen, self.free = True, job, False
            for i in [i for i in self.app.opened if i.startswith(f"{job}/")]:
                del self.app.opened[i]          # agents open while they work
        self.picture.flights, self.picture.arrived = [], {}
        self.draw()

    def action_agents(self) -> None:
        if (n := self.node) and n.swarm:
            self.app.project, self.app.agent = n.swarm, n.agent or None
        self.app.show("agents")
