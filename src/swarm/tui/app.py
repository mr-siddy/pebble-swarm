"""The terminal app's screen. A message starts a swarm on a copy of the folder it was opened in; the swarm's
agents show below it while they work."""
from __future__ import annotations

import asyncio
import os
import re
import signal
import time
import webbrowser
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from uuid import uuid4

import typer
from rich.table import Table
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.message import Message
from textual.widgets import OptionList, Static, TextArea
from textual.widgets.option_list import Option

from swarm import cli, service
from swarm.install import InstallError
from swarm.tui import feed, logo, patches, running
from swarm.tui.kept import Kept
from swarm.tui.client import ApiError, Client
from swarm.tui.running import Program, Suggestion
from swarm.tui.theme import AMBER, CSS, GREEN, MODE, MUTED, PROMPT, RED, UNDER
from swarm.tui.views import VIEWS, Agents, Bar, DiffScreen, Graph

POLL_S, TICK_S = 1.0, 0.12

# how the agents work together: shift+tab goes to the next one
MODES = (("adaptive_swarm", "adaptive swarm", "two agents build side by side, then another one checks and finishes the best result"),
         ("independent_branches", "independent branches", "every agent tries alone; the first result that passes wins"),
         ("planning_team", "planning team", "several plan, then one builds"),
         ("restarted_solo", "one at a time", "one agent; a fresh one takes over if needed"))

COMMANDS = {"login": "sign in with another Claude or Codex account",
            "agents": "every swarm, its agents and their work, live (tab)",
            "graph": "swarms, agents and their work as a tree (tab, tab)",
            "logins": "the logins and models your swarm can use",
            "use": "choose which of them work: /use claude work, or /use all",
            "mode": "how the agents work together (shift+tab)",
            "diff": "show what the swarm changed",
            "apply": "put results in your folder; /apply ask waits for this each time, /apply auto does not",
            "undo": "take the last result out of your folder again",
            "run": "start the project on your computer, after asking you; /run npm start runs that",
            "stop": "stop the working swarm (esc), or what /run started", "new": "start over with the folder as it is now",
            "resume": "go on with an earlier conversation", "web": "open the web app in the browser",
            "help": "commands and keys", "quit": "leave; a working swarm goes on"}
KEYS = (("enter", "send"), ("ctrl+j", "new line"), ("tab", "chat, agents, graph"), ("shift+tab", "how the agents work together"),
        ("ctrl+o", "show every step"), ("esc", "stop the swarm"), ("↑ ↓", "earlier messages"),
        ("ctrl+c", "clear, then leave"))
# `pebble-swarm connect codex --name work`, meant for the shell
NOT_HERE = re.compile(r"!?\s*(?:uv run )?pebble-swarm(?:\s+connect\s+(claude|codex)(?:\s+--name[ =](\S+))?|"
                      r"\s+(?:connect|disconnect|sources|start|stop|setup|doctor|submit|status|cancel|result|ui)(?:\s+\S+){0,4})?\s*")
LOGINS = {"claude": "Claude Code", "codex": "Codex"}


@dataclass
class Turn:
    """One message and its swarm."""
    text: str
    job: str
    view: Static
    detail: dict = field(default_factory=dict)
    patch: bytes | None = None
    files: list[tuple[str, int, int]] = field(default_factory=list)
    applied: bool = False
    problem: str = ""                   # why it could not be put in the folder

    @property
    def working(self) -> bool:
        return self.detail.get("state") != "closed"


class Prompt(TextArea):
    """The input: enter sends, ctrl+j makes a new line, and the arrows also walk the menu and the history."""

    class Sent(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    BINDINGS = [Binding("ctrl+j", "newline", show=False)]

    def __init__(self, **kwargs) -> None:
        super().__init__(compact=True, highlight_cursor_line=False, **kwargs)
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

    async def _on_key(self, event: events.Key) -> None:
        menu = self.app.query_one("#menu", OptionList)
        key = event.key
        if menu.display and key in ("up", "down", "tab", "enter"):
            if key in ("up", "down"):
                menu.action_cursor_up() if key == "up" else menu.action_cursor_down()
            else:
                self.app.take(send=key == "enter")
        elif key == "enter":
            if text := self.text.strip():
                self.fill("")
                self.post_message(self.Sent(text))
        elif key in ("up", "down") and self.sent_before and self.cursor_location[0] == (0 if key == "up" else self.document.line_count - 1):
            self.at = min(max(self.at + (-1 if key == "up" else 1), 0), len(self.sent_before))
            self.fill(self.sent_before[self.at] if self.at < len(self.sent_before) else "")
        elif key == "tab":
            self.app.turn(1)
        else:
            return await super()._on_key(event)
        event.stop()
        event.prevent_default()


class SwarmApp(App[None]):
    CSS = CSS
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+c", "leave", show=False, priority=True), Binding("escape", "stop", show=False),
                Binding("shift+tab", "mode", show=False, priority=True),
                Binding("ctrl+o", "everything", show=False, priority=True)]

    def __init__(self, home: Path, folder: Path, client: Client | None = None, own_service: bool = True) -> None:
        super().__init__(ansi_color=True)
        self.home, self.folder, self.client, self.own_service = home, folder, client or Client(), own_service
        self.whole_disk = Path.home().is_relative_to(folder)      # never copied for the agents
        self.kept = Kept(home)
        self.chat, self.started = str(uuid4()), False
        self.turns: list[Turn] = []
        self.queue: list[str] = []
        self.sources: list[dict] = []
        self.chosen: list[str] = []         # empty: every one
        self.mode = self.tick = 0
        self.everything = self.ready = self.sending = False
        self.note, self.leaving_at = "", 0.0
        self.world: dict | None = None      # what the other views show: GET /world, and swarms in full
        self.details: dict[str, dict] = {}
        self.opened: dict[str, bool] = {}   # what the person opened or closed in the graph
        self.job: str | None = None         # the swarm and the agent chosen there
        self.agent: str | None = None
        self.menu_for: str | None = None    # what the open menu chooses: a command, or its argument
        self.program: Program | None = None         # what runs, or ran last, on this computer
        self.program_view: Static | None = None
        self.program_state: tuple = ()
        self.launching = False
        self.asking: Suggestion | None = None       # the command the open menu is about
        self.asked_with = ""                        # the message that led to it

    # ---------------------------------------------------------------- the screen

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="feed", can_focus=False):
            yield Static(self.header(), id="head")
        with Horizontal(id="ask"):
            yield Static(PROMPT)
            yield Prompt(id="prompt", placeholder="What should the swarm do?")
        yield OptionList(id="menu")
        yield Static(id="foot")

    async def on_mount(self) -> None:
        self.query_one("#menu").can_focus = False
        self.prompt.focus()
        self.draw_foot()
        self.set_interval(TICK_S, self.animate)
        self.watch_signals()
        self.connect_service()
        self.follow()

    @property
    def prompt(self) -> Prompt:
        return self.query_one("#prompt", Prompt)

    def header(self) -> Table:
        where = str(self.folder).replace(str(Path.home()), "~", 1)
        names = [s["name"] for s in self.using()]
        who = f"{len(names)} login{'s' * (len(names) != 1)} · {', '.join(names)}" if names else "no logins yet" if self.ready else "starting"
        about = Text.assemble(("Pebble Swarm", "bold"), (f" v{metadata.version('pebble-swarm')}", MUTED), "\n",
                              (feed.clean(who, 200), MUTED), "\n", (feed.clean(where, 300), MUTED), "\n\n",
                              ("Starts with an empty project. Open it inside a folder to work on that." if self.whole_disk else
                               "Agents work on a copy. Your files change only when you type /apply." if self.kept.ask else
                               "Agents work on a copy. Results that pass go into this folder; /undo takes them back.", MUTED))
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True, width=logo.WIDTH)
        grid.add_column(vertical="middle")
        grid.add_row(logo.render(), about)
        return grid

    def draw_head(self) -> None:
        self.query_one("#head", Static).update(self.header())
        self.draw_foot()

    def draw_foot(self) -> None:
        line = Text(no_wrap=True, overflow="ellipsis")
        if self.note:
            line.append(self.note, AMBER)
        else:
            line.append(f"{MODE} {MODES[self.mode][1]}", AMBER)
            line.append(" (shift+tab to cycle)", MUTED)
            line.append(" · esc to stop" if self.working() else " · / for commands", MUTED)
            if self.program and self.program.going:
                line.append(f" · {self.program.url or 'your program'} {'runs' if self.program.url else 'was started'}", GREEN)
            line.append(" · tab for agents and graph", MUTED)
            if self.queue:
                line.append(f" · {len(self.queue)} waiting", MUTED)
        self.query_one("#foot", Static).update(line)

    def add(self, what, classes: str = "") -> Static:
        view, box = Static(what, classes=classes, markup=False), self.query_one("#feed", VerticalScroll)
        box.mount(view)
        self.bottom()
        return view

    def bottom(self) -> None:
        self.query_one("#feed", VerticalScroll).scroll_end(animate=False)

    def say(self, text: str, colour: str = "") -> Static:
        return self.add(Text.assemble((f"  {UNDER} ", MUTED), (feed.clean(text), colour)))

    def flash(self, note: str, seconds: float = 2.0) -> None:
        self.note = note
        self.draw_foot()

        def over() -> None:
            if self.note == note:
                self.note = ""
                self.draw_foot()
        self.set_timer(seconds, over)

    # ---------------------------------------------------------------- the views: chat, agents, graph

    def show(self, view: str, job: str | None = None) -> None:
        """Go to a view; the chat is always underneath."""
        while len(self.screen_stack) > 1:
            self.pop_screen()
        if view != "chat":
            self.push_screen(Agents() if view == "agents" else Graph(job))

    def action_turn(self, by: int) -> None:
        self.turn(by)

    def turn(self, by: int) -> None:
        names = [name for name, _ in VIEWS]
        bar = next((s.query_one(Bar).here for s in reversed(self.screen_stack) if s.query(Bar)), "chat")
        self.show(names[(names.index(bar) + by) % len(names)])

    async def load_world(self) -> None:
        self.world = await self.client.get("/world")

    async def load_detail(self, job: str) -> None:
        """One swarm in full; a finished one does not change any more."""
        if self.details.get(job, {}).get("state") != "closed":
            self.details[job] = await self.client.get(f"/jobs/{job}/detail")

    # ---------------------------------------------------------------- the service

    @work(group="service", exclusive=True)
    async def connect_service(self) -> None:
        view = None
        try:
            if self.own_service and (not await self.client.up() or await asyncio.to_thread(service.outdated, self.home)):
                view = self.say("Starting Pebble Swarm")
                await self.start_service(view)
            await self.load_sources()
        except (ApiError, service.ServiceError, InstallError, OSError) as e:
            self.say(f"{e}", RED)
            self.say("Fix this, then send any message to try again. `pebble-swarm doctor` checks the installation.", MUTED)
            return
        if view:
            view.update(Text.assemble((f"  {UNDER} ", MUTED), ("Pebble Swarm is running", GREEN)))
        self.ready = True
        self.draw_head()
        if not self.sources:
            self.say("Connect your first agent: type /login")
        await self.tell_waiting()
        await self.send_next()

    async def tell_waiting(self) -> None:
        """A result that was ready after the window was closed, or that nobody took, is easily missed."""
        if self.whole_disk or self.started:
            return
        chats = [c for c in (await self.client.get("/chats"))["chats"] if c["folder"] == str(self.folder.resolve())]
        if chats and chats[0].get("working"):
            self.say(f"A swarm is still working here: {feed.clean(chats[0]['title'], 80)}. /resume shows it.", AMBER)
        elif chats and chats[0].get("outcome") in feed.KEPT and chats[0].get("job_id") not in self.kept.applied():
            self.say(f"The last result here may not be in this folder yet: {feed.clean(chats[0]['title'], 80)}. "
                     "/resume shows it, then /apply puts it here.", AMBER)

    async def start_service(self, view: Static) -> None:
        if await asyncio.to_thread(service.outdated, self.home):        # upgraded while it was running
            try:
                busy = any(j["state"] != "closed" for j in (await self.client.get("/jobs"))["jobs"])
            except ApiError:
                busy = False
            if busy:
                self.say("Pebble Swarm was upgraded, but a swarm is still working. The new version starts after it ends.", AMBER)
                return
            await asyncio.to_thread(service.stop, self.home)

        def tell(line: str) -> None:
            self.call_from_thread(view.update, Text.assemble((f"  {UNDER} ", MUTED), line))
        await asyncio.to_thread(service.start, self.home, None, tell)

    def starting(self) -> bool:
        return any(w.group == "service" and not w.is_finished for w in self.workers)

    async def load_sources(self) -> None:
        self.sources = (await self.client.get("/sources"))["sources"]
        self.chosen = [n for n in self.chosen if any(s["name"] == n for s in self.sources)]

    def using(self) -> list[dict]:
        return [s for s in self.sources if not self.chosen or s["name"] in self.chosen]

    # ---------------------------------------------------------------- messages and their swarms

    def working(self) -> Turn | None:
        return next((t for t in self.turns if t.working), None)

    @on(Prompt.Sent)
    async def sent(self, event: Prompt.Sent) -> None:
        self.prompt.remember(event.text)
        self.add(Text.assemble((f"{PROMPT} ", MUTED), feed.clean(event.text)), "mine")
        if event.text.startswith("/") and event.text[1:].split(None, 1)[:1] and "/" not in event.text[1:].split(None, 1)[0]:
            await self.command(*event.text[1:].split(None, 1))
            return
        if hint := NOT_HERE.fullmatch(event.text):
            agent, name = hint[1], hint[2]
            self.say("That is a command for a normal terminal, so it was not given to the swarm. "
                     + (f"Here, type /login {agent}{' ' + name if name else ''}" if agent else "Here, type / to see what there is."), AMBER)
            return
        if running.asked_to_run(event.text) and not self.working() and not self.queue and (what := self.suggestion()):
            self.ask_to_run(what, message=event.text)
            return
        self.queue.append(event.text)
        if not self.ready and not self.starting():
            self.connect_service()
        await self.send_next()
        self.draw_foot()

    async def send_next(self) -> None:
        if not self.queue or not self.ready or self.sending or self.working():
            return
        if not self.sources:
            self.queue.clear()
            self.say("No agent is connected yet. Type /login first, then send it again.", AMBER)
            return
        self.sending = True
        text = self.queue.pop(0)
        # looking up how to start it is not work for a team
        how = "restarted_solo" if running.asked_to_run(text) else MODES[self.mode][0]
        body = {"text": text, "strategy": how, "sources": self.chosen or None}
        try:
            if self.started:
                r = await self.client.post(f"/chats/{self.chat}/messages", body)
            else:
                r = await self.client.post("/chats", body | {"id": self.chat, "folder": None if self.whole_disk else str(self.folder)})
            if not self.started and (n := r.get("too_large")):
                self.say(f"{n} large file{'s' * (n != 1)} that git does not track {'are' if n != 1 else 'is'} not in the agents' copy: "
                         "all together the folder is too large for this computer now", AMBER)
            self.started = True
            self.job, self.agent = r["job_id"], None
            self.turns.append(Turn(text, r["job_id"], self.add(Text("Getting the swarm ready", MUTED))))
        except ApiError as e:
            self.say(str(e), RED)
            self.ready = e.status is not None
        finally:
            self.sending = False
        self.draw_foot()

    @work(group="follow", exclusive=True)
    async def follow(self) -> None:
        """Ask how the working swarm is doing, for as long as the app is open."""
        while True:
            if turn := self.working():
                try:
                    await self.refresh_turn(turn)
                    if not turn.working:
                        await self.put_in_folder(turn)
                        self.offer(turn)
                    if self.note == "Reconnecting":
                        self.note = ""
                except ApiError:
                    self.note = "Reconnecting"
                self.draw_foot()
                await self.send_next()
            await asyncio.sleep(POLL_S)

    async def refresh_turn(self, turn: Turn) -> None:
        d = await self.client.get(f"/jobs/{turn.job}/detail")
        digest = feed.result_digest(d)
        if digest and turn.patch is None:
            turn.patch = await self.client.patch(turn.job, digest)
            turn.files = await asyncio.to_thread(patches.changes, turn.patch)
        turn.detail = d
        self.draw(turn)

    async def put_in_folder(self, turn: Turn) -> None:
        """A result that passed goes into the folder, unless the user wants to be asked. One whose tests fail,
        or that needs an earlier result they do not have, waits for /apply."""
        before = [t for t in self.turns[:self.turns.index(turn)] if t.patch and not t.applied]
        if not turn.patch or turn.detail.get("outcome") != "accepted" or self.whole_disk or before or self.kept.ask:
            return
        if patches.makes_links(turn.patch):
            turn.problem = "it creates links to other places. Look at /diff first"
        else:
            await self.put([turn])
        self.draw(turn)

    async def put(self, turns: list[Turn]) -> bool:
        try:
            await asyncio.to_thread(patches.apply, self.folder, [t.patch or b"" for t in turns])
        except (patches.ApplyError, OSError) as e:
            turns[-1].problem = f"{feed.clean(e, 300)}. Your files are not as they were when this conversation began"
            return False
        for t in turns:
            t.applied, t.problem = True, ""
        self.remember(turns, True)
        return True

    def remember(self, turns: list[Turn], applied: bool) -> None:
        try:
            self.kept.mark([t.job for t in turns], applied)
        except OSError as e:
            self.say(f"Pebble Swarm could not note this for the next time: {e.strerror}", AMBER)

    def draw(self, turn: Turn) -> None:
        box = self.query_one("#feed", VerticalScroll)
        low = box.scroll_offset.y >= box.max_scroll_y - 1       # a reader who scrolled up stays there
        turn.view.update(feed.swarm(turn.detail, tick=self.tick, everything=self.everything, files=turn.files, applied=turn.applied,
                                    problem=turn.problem))
        if low:
            self.call_after_refresh(self.bottom)

    def animate(self) -> None:
        self.tick += 1
        turn = self.working()
        if turn and turn.detail:
            self.draw(turn)
        self.draw_program()

    # ---------------------------------------------------------------- keys

    def action_mode(self) -> None:
        if len(self.screen_stack) > 1:
            self.turn(-1)
            return
        self.mode = (self.mode + 1) % len(MODES)
        self.draw_foot()

    def action_everything(self) -> None:
        self.everything = not self.everything
        for t in self.turns:
            if t.detail:
                self.draw(t)
        self.flash("Every step is shown" if self.everything else "Only the latest steps are shown")

    async def action_stop(self) -> None:
        if self.query_one("#menu").display:
            self.close_menu()
        elif self.working():
            await self.stop_swarm()

    def action_leave(self) -> None:
        if len(self.screen_stack) > 1:
            self.show("chat")
        elif self.prompt.text:
            self.prompt.fill("")
        elif time.monotonic() - self.leaving_at < 2:
            self.exit()
        else:
            self.leaving_at = time.monotonic()
            self.flash("Press ctrl+c again to leave" + (". The swarm goes on without this window" if self.working() else "") +
                       (". What runs on your computer stops" if self.program and self.program.going else ""))

    # ---------------------------------------------------------------- the menu

    @on(TextArea.Changed)
    def typed(self) -> None:
        text = self.prompt.text
        if text.startswith("/") and not any(c.isspace() for c in text):
            self.open_menu("", [(name, about) for name, about in COMMANDS.items() if name.startswith(text[1:])])
        elif self.menu_for == "":
            self.close_menu()
        elif self.menu_for and text:
            self.close_menu()

    def open_menu(self, choosing: str, rows: list[tuple[str, str]]) -> None:
        menu = self.query_one("#menu", OptionList)
        menu.clear_options()
        wide = max((len(r[0]) for r in rows), default=0) + 3
        for name, about in rows:
            shown = f"/{name}" if choosing == "" else name
            menu.add_option(Option(Text.assemble(f"{shown:<{wide}}", (about, MUTED), no_wrap=True, overflow="ellipsis"), id=name))
        menu.display, self.menu_for = bool(rows), choosing if rows else None
        menu.highlighted = 0 if rows else None

    def close_menu(self) -> None:
        self.query_one("#menu").display, self.menu_for = False, None

    @on(OptionList.OptionSelected, "#menu")         # not the rows of the other views
    def clicked(self) -> None:
        self.take(send=True)

    def take(self, send: bool) -> None:
        """Use the highlighted line of the menu."""
        menu = self.query_one("#menu", OptionList)
        if menu.highlighted is None or self.menu_for == "approve" and not send:      # tab approves nothing
            return
        name, choosing = menu.get_option_at_index(menu.highlighted).id or "", self.menu_for
        self.close_menu()
        if choosing == "approve":
            self.answered(name)
            return
        if choosing == "" and not send:
            self.prompt.fill(f"/{name} ")
            return
        self.prompt.fill("")
        self.prompt.post_message(Prompt.Sent(f"/{name}" if choosing == "" else f"/{choosing} {name}"))

    # ---------------------------------------------------------------- the commands: do_<name>

    async def command(self, name: str, rest: str = "") -> None:
        if name not in COMMANDS:
            self.say(f"There is no command /{name}. Type / to see them all.", RED)
            return
        try:
            await getattr(self, f"do_{name}")(rest.strip())
        except ApiError as e:
            if e.status is None and self.starting():
                self.say("Pebble Swarm is still starting. Try again in a moment.", AMBER)
            else:
                self.say(str(e), RED)

    async def do_help(self, _: str) -> None:
        table = Table.grid(padding=(0, 3))
        for name, about in COMMANDS.items():
            table.add_row(Text(f"  /{name}", GREEN), about)
        table.add_row("", "")
        for key, about in KEYS:
            table.add_row(Text(f"  {key}", AMBER), about)
        self.add(table)

    async def do_agents(self, _: str) -> None:
        self.show("agents")

    async def do_graph(self, _: str) -> None:
        self.show("graph")

    async def do_logins(self, _: str) -> None:
        await self.load_sources()
        self.draw_head()
        if not self.sources:
            self.say("Nothing is connected yet. Type /login.")
            return
        checks = await asyncio.gather(*(self.state_of(s) for s in self.sources))
        table = Table.grid(padding=(0, 3))
        used = {s["name"] for s in self.using()}
        for s, (state, colour) in zip(self.sources, checks):
            program = LOGINS.get(s["agent"], s["agent"])
            kind = {"api": " with an API key", "endpoint": " with your model server"}.get(s["kind"], "")
            table.add_row(Text(f"  ● {s['name']}", GREEN if s["name"] in used else MUTED), program + kind, Text(s["model"], MUTED),
                          f"up to {s['max_parallel']} at once", Text(state if s["name"] in used else f"{state}, not used", colour))
        self.add(table)

    async def state_of(self, s: dict) -> tuple[str, str]:
        if s["blocked_until"]:
            return "limit reached or signed out; waiting", AMBER
        if not s["key_loaded"]:
            return "its API key is missing", RED
        if s["kind"] == "subscription" and not (await self.client.post(f"/sources/{s['name']}/check"))["logged_in"]:
            return f"not signed in: /login {s['agent']} {s['name']}", RED
        return "ready", GREEN

    async def do_use(self, rest: str) -> None:
        names = rest.replace(",", " ").split()
        known = [s["name"] for s in self.sources]
        if not names:
            self.open_menu("use", [("all", "every login")] + [(s["name"], LOGINS.get(s["agent"], s["agent"])) for s in self.sources])
        elif names == ["all"]:
            self.chosen = []
            self.say("The swarm uses every login")
        elif wrong := [n for n in names if n not in known]:
            self.say(f"There is no login {wrong[0]}. You have: {', '.join(known) or 'none'}", RED)
        else:
            self.chosen = names
            self.say(f"The swarm uses only {', '.join(names)}")
        self.draw_head()

    async def do_login(self, rest: str) -> None:
        agent, _, name = rest.partition(" ")
        if not agent:
            self.open_menu("login", [(a, f"{label}: its own sign-in opens here") for a, label in LOGINS.items()])
            return
        if agent not in LOGINS:
            self.say("Say which one: /login claude or /login codex, and a name if you like: /login claude work", RED)
            return
        if not self.ready:
            self.say("Pebble Swarm is still starting. Try again in a moment.", AMBER)
            return
        await self.load_sources()
        name, taken = name.strip(), {s["name"] for s in self.sources}
        if not name:            # a login that is there already is signed in again only by its name
            name = next(n for n in [agent, *(f"{agent}-{i}" for i in range(2, 100))] if n not in taken)
        said = await self.sign_in(agent, name)
        await self.load_sources()
        self.draw_head()
        if said:
            self.say(said, RED)
        else:
            self.say(f"Signed in to {LOGINS[agent]} as {name}. Its agents have internet access and can read this login, "
                     "so use it only on code you trust.")
            await self.send_next()

    async def sign_in(self, agent: str, name: str) -> str | None:
        """The CLI's own sign-in, which needs the terminal for itself. Nothing here sees what is typed."""
        with self.suspend():
            print(f"\nSigning in to {LOGINS[agent]} as {name}. Afterwards you are back in Pebble Swarm.\n")
            try:
                cli.connect(agent, api=False, model=None, name=name, parallel=None, base_url=None, key_env=None,
                            context=None, input_price=None, output_price=None)
                return None
            except (typer.Exit, KeyboardInterrupt):
                input("\nIt was not connected. Press enter to go back. ")
                return f"{name} was not connected"

    async def do_mode(self, rest: str) -> None:
        nth = next((i for i, m in enumerate(MODES) if rest and rest in (m[0], m[1])), None)
        if nth is None:
            self.open_menu("mode", [(label, about) for _, label, about in MODES])
            return
        self.mode = nth
        self.say(f"{MODES[nth][1].capitalize()}: {MODES[nth][2]}")
        self.draw_foot()

    async def do_diff(self, _: str) -> None:
        turn = next((t for t in reversed(self.turns) if t.patch), None)
        if turn is None or turn.patch is None:
            self.say("There are no changes to show yet")
        else:
            self.push_screen(DiffScreen(turn.patch))

    async def do_apply(self, rest: str) -> None:
        if rest in ("ask", "auto"):
            self.kept.ask = rest == "ask"
            self.say("Results wait until you type /apply" if self.kept.ask else "Results that pass go into your folder by themselves")
            self.draw_head()
            return
        if rest:
            self.say("Type /apply, /apply ask or /apply auto", RED)
            return
        todo = [t for t in self.turns if t.patch and not t.applied]
        if self.whole_disk:
            self.say("This conversation has no folder. /web lets you download the project.", AMBER)
        elif not todo:
            self.say("There is nothing new to apply")
        else:
            if not await self.put(todo):
                self.say(f"Nothing was changed: {todo[-1].problem}. /new starts from them as they are now.", RED)
                return
            for t in todo:
                self.draw(t)
            names = sorted({f[0] for t in todo for f in t.files})
            self.say(f"Changed in your folder: {', '.join(names)}", GREEN)

    async def do_undo(self, _: str) -> None:
        turn = next((t for t in reversed(self.turns) if t.patch and t.applied), None)
        if turn is None:
            self.say("No result of this conversation is in your folder")
            return
        try:
            await asyncio.to_thread(patches.undo, self.folder, turn.patch or b"")
        except (patches.ApplyError, OSError) as e:
            self.say(f"Nothing was changed: {feed.clean(e, 300)}. These files were changed after the swarm's result came", RED)
            return
        turn.applied = False
        self.remember([turn], False)
        self.draw(turn)
        self.say("Your folder is as it was before that result. /apply puts it back.")

    async def do_stop(self, rest: str) -> None:
        going = self.program is not None and self.program.going
        if rest not in ("", "swarm", "program"):
            self.say("Type /stop, /stop swarm or /stop program", RED)
        elif not rest and going and self.working():
            self.open_menu("stop", [("swarm", "the working swarm"), ("program", "what runs on your computer")])
        elif rest == "program" or not rest and going:
            if self.program and going:
                self.run_worker(self.program.stop(), group="stop")
                self.flash("Stopping what runs on your computer")
            else:
                self.say("Nothing that was started here runs on your computer")
        else:
            await self.stop_swarm()

    async def stop_swarm(self) -> None:
        self.queue.clear()
        if turn := self.working():
            await self.client.post(f"/jobs/{turn.job}/cancel")
            self.flash("Stopping the swarm")
        else:
            self.say("No swarm is working")

    # ---------------------------------------------------------------- running the project on this computer

    async def do_run(self, rest: str) -> None:
        if rest:
            self.ask_to_run(Suggestion(feed.clean(rest)), own=True)
        elif what := self.suggestion():
            self.ask_to_run(what)
        else:
            self.say("No agent has said yet how to start this. Ask for it, with: start the server. Or give the command: /run npm start")

    @staticmethod
    def suggested_by(turn: Turn) -> Suggestion | None:
        good = feed.result_digest(turn.detail) or turn.detail.get("reason") == "answered"
        return running.suggested(feed.answer(turn.detail)) if good else None

    def suggestion(self) -> Suggestion | None:
        """The latest one of this conversation."""
        return next((s for t in reversed(self.turns) if (s := self.suggested_by(t))), None)

    def offer(self, turn: Turn) -> None:
        """After a swarm: ask at once if starting it was all they wanted, else only say that it can be started."""
        if self.whole_disk or not (what := self.suggested_by(turn)):
            return
        if running.asked_to_run(turn.text) or turn.detail.get("reason") == "answered":
            self.ask_to_run(what)
        else:
            self.say("/run starts it on your computer, after asking you", MUTED)

    def ask_to_run(self, what: Suggestion, own: bool = False, message: str = "") -> None:
        """Show all of a command and ask. `own`: the user typed it. `message`: what they asked, if an agent could
        look again instead."""
        if self.whole_disk:
            self.say("This conversation has no folder to run something in. Open Pebble Swarm inside your project.", AMBER)
            return
        if not own and any(t.patch and not t.applied for t in self.turns):
            self.say("The latest changes are not in your folder yet. /apply puts them there, then /run starts it.", AMBER)
            return
        where = feed.clean(str(self.folder).replace(str(Path.home()), "~", 1), 300)
        ask = Text.assemble((f"  {UNDER} ", MUTED), (f"Run this on your computer, in {where}?", AMBER), f"\n\n    {what.command}\n",
                            (f"\n    It should answer at {what.url}." if what.url else "",  MUTED),
                            ("\n    It does not run in a container: it can do everything you can." +
                             ("" if own else " An agent wrote this command, so read it first."), MUTED))
        if self.program and self.program.going:
            ask.append("\n    What runs now is stopped first.", MUTED)
        if self.prompt.text or self.query_one("#menu").display:      # an enter meant for something else must not approve it
            self.add(ask.append("\n    /run asks you again.", AMBER))
            return
        self.add(ask)
        no, yes = ("no", "do not run it"), ("yes", "run it")
        self.asking, self.asked_with = what, message
        self.open_menu("approve", ([yes, no] if own else [no, yes]) + ([("ask", "let an agent look again how to start it")] if message else []))

    def answered(self, choice: str) -> None:
        what, self.asking = self.asking, None
        if choice == "yes" and what:
            self.launch(what)
        elif choice == "ask":
            self.queue.append(self.asked_with)
            self.run_worker(self.send_next())
        else:
            self.say("It was not run", MUTED)

    @work(group="launch")
    async def launch(self, what: Suggestion) -> None:
        if self.launching:
            return
        self.launching = True
        try:
            if self.program and self.program.going:
                await self.program.stop()
                self.draw_program()
            if what.url and await running.taken(what.url):
                self.say(f"It was not started: another program already answers at {what.url}. End that one first.", RED)
                return
            program = Program(what, self.folder)
            await program.start()
            self.program, self.program_state = program, ()
            self.program_view = self.add(running.shown(program, 0, False))
        except OSError as e:
            self.say(f"It could not be started: {e.strerror}", RED)
        finally:
            self.launching = False

    def draw_program(self) -> None:
        p, view = self.program, self.program_view
        if not p or not view or not (p.going or self.program_state[:1] != (False,)):
            return
        box = self.query_one("#feed", VerticalScroll)
        low = box.scroll_offset.y >= box.max_scroll_y - 1
        view.update(running.shown(p, self.tick, self.everything))
        if low:
            self.call_after_refresh(self.bottom)
        if self.program_state != (state := (p.going, p.url)):
            self.program_state = state
            self.draw_foot()

    async def on_unmount(self) -> None:
        if self.program:
            await self.program.stop()

    def watch_signals(self) -> None:
        """A closed terminal window must not leave the program behind: nobody could stop it from here."""
        def end(number: int) -> None:
            if self.program:
                self.program.kill()
            signal.signal(number, signal.SIG_DFL)
            os.kill(os.getpid(), number)
        for number in (signal.SIGHUP, signal.SIGTERM):
            try:
                asyncio.get_running_loop().add_signal_handler(number, end, number)
            except (RuntimeError, ValueError):          # not in the main thread
                return

    async def do_new(self, _: str) -> None:
        if self.working():
            self.say("A swarm is still working. Wait for it, or type /stop.", AMBER)
            return
        self.forget(str(uuid4()), started=False)

    def forget(self, chat: str, started: bool) -> None:
        self.chat, self.started = chat, started
        self.turns.clear()
        self.queue.clear()
        for view in self.query("#feed > Static").results(Static):
            if view.id != "head" and not (view is self.program_view and self.program and self.program.going):
                view.remove()

    async def do_resume(self, rest: str) -> None:
        if self.working():
            self.say("A swarm is still working. Wait for it, or type /stop.", AMBER)
            return
        folder = None if self.whole_disk else str(self.folder.resolve())
        chats = [c for c in (await self.client.get("/chats"))["chats"] if c["folder"] == folder]
        if not chats:
            self.say("There is no earlier conversation about this folder")
        elif not rest:
            self.open_menu("resume", [(c["id"][:8], feed.clean(c["title"], 80)) for c in chats[:20]])
        elif not (found := next((c for c in chats if c["id"].startswith(rest)), None)):
            self.say(f"There is no conversation {rest} about this folder", RED)
        else:
            messages = (await self.client.get(f"/chats/{found['id']}"))["messages"]
            self.forget(found["id"], started=True)
            for m in messages:
                self.add(Text.assemble((f"{PROMPT} ", MUTED), feed.clean(m["text"])), "mine")
                turn = Turn(m["text"], m["job_id"], self.add(Text("Loading", MUTED)), applied=m["job_id"] in self.kept.applied())
                self.turns.append(turn)
                await self.refresh_turn(turn)

    async def do_web(self, _: str) -> None:
        code = (await self.client.post("/ui/codes"))["code"]
        opened = await asyncio.to_thread(webbrowser.open, f"{cli.api_url()}/#connect={code}")
        self.say("Opened in your browser" if opened else "No browser could be opened. In another terminal: pebble-swarm ui")

    async def do_quit(self, _: str) -> None:
        self.exit()


def run(home: Path, folder: Path) -> None:
    app = SwarmApp(home, folder, own_service="SWARM_API_URL" not in os.environ)
    try:
        app.run()
    finally:
        if app.program:
            app.program.kill()
    if app.working():
        typer.echo("The swarm goes on. Open pebble-swarm here again and type /resume to see it and get its files.")
