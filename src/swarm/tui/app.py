"""The terminal app's screen: the chat with the swarm of the folder it was opened in. The swarm's orchestrator gets each
message; what it and the agents do shows below the message while they work."""
from __future__ import annotations

import asyncio
import functools
import os
import re
import signal
import tempfile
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
from textual.css.query import NoMatches
from textual.widgets import OptionList, Static, TextArea

from swarm import cli, preferences, service
from swarm.install import InstallError
from swarm.names import ORCHESTRATOR
from swarm.tui import attach, choose, feed, logo, patches, running
from swarm.tui.kept import Kept
from swarm.tui.client import ApiError, Client
from swarm.tui.prompt import Prompt
from swarm.tui.running import Program, Suggestion
from swarm.tui.side import KEY, NARROW, Board, Split, link
from swarm.tui.terminal import stay_at_end
from swarm.tui.theme import AMBER, CSS, GREEN, MODE, MUTED, PROMPT, RED, SAND, UNDER
from swarm.tui.views import VIEWS, Agents, Bar, DiffScreen, Graph, Panel

POLL_S, TICK_S = 1.0, 0.12
LISTEN = 3              # looks at a quiet swarm: one of so many; a message may come from another window
NAMES_S = 5.0           # how old the list of files may be that @ offers
SHOWN = 4               # earlier messages when the app opens

# how the agents work together: shift+tab goes to the next one
MODES = (("orchestrated", "the orchestrator decides", "it answers you, or gives the work to one agent or to several"),
         ("adaptive_swarm", "adaptive swarm", "two agents build side by side, then another one checks and finishes the best result"),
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
            "plans": "the designs and plans of this project, with their versions",
            "shots": "open the screenshots of the latest result",
            "apply": "put results in your folder; /apply ask waits for this each time, /apply auto does not",
            "undo": "take the last result out of your folder again",
            "model": "choose the model and effort of the orchestrator and of the agents",
            "preferences": "how the orchestrator is to work, always: /preferences Ask me first",
            "run": "start the project on your computer, after asking you; /run npm start runs that",
            "stop": "stop the working swarm (esc), or what /run started",
            "new": "start anew: agents that know nothing of what was said; your files stay",
            "resume": "go on with an earlier conversation that has no folder", "web": "open the web app in the browser",
            "help": "commands and keys", "quit": "leave; a working swarm goes on"}
KEYS = (("enter", "send"), ("@Flint …", "write to one agent, also while it works; its page in the agents view does the same"),
        ("@file", "give agents a file or folder; ~/ and / find those outside this one"), ("ctrl+v", "paste an image, also a file you copied"),
        ("ctrl+j", "new line"), ("tab", "chat, agents, graph"), ("shift+tab", "how the agents work together"),
        ("ctrl+o", "show every step"), (KEY, "the messages between the agents, beside the chat; on an agent's page, its files"), ("esc", "stop the swarm"), ("↑ ↓", "earlier messages"),
        ("ctrl+c", "clear, then leave"))
# `pebble-swarm connect codex --name work`, meant for the shell
NOT_HERE = re.compile(r"!?\s*(?:uv run )?pebble-swarm(?:\s+connect\s+(claude|codex)(?:\s+--name[ =](\S+))?|"
                      r"\s+(?:connect|disconnect|sources|start|stop|setup|doctor|submit|status|cancel|result|ui)(?:\s+\S+){0,4})?\s*")
LOGINS = {"claude": "Claude Code", "codex": "Codex"}


@dataclass
class Turn:
    """One message, and the round of work it started, if it did."""
    text: str
    view: Static
    id: str = ""
    state: str = "started"              # as in GET /chats/{id}: started, waiting, telling, told, dropped or failed
    to: str | None = None               # the name of the agent it is for; None: the orchestrator
    job: str | None = None
    facts: dict = field(default_factory=dict)
    detail: dict = field(default_factory=dict)
    patch: bytes | None = None
    files: list[tuple[str, int, int]] = field(default_factory=list)
    given: list[dict] = field(default_factory=list)         # what the person added to it
    applied: bool = False
    problem: str = ""                   # why it could not be put in the folder
    documents: bytes | None = None      # a design or plan that goes in even if the result does not; `patch` is then without it
    wrote: bool = False                 # it is in the folder

    @property
    def working(self) -> bool:
        return self.job is not None and self.detail.get("state") != "closed"

    @property
    def pending(self) -> bool:
        """It is not known yet what becomes of it."""
        return self.job is None and self.state in ("started", "waiting", "telling")


class ChatPrompt(Prompt):
    """The arrows also walk the menu, and tab goes to the next view."""

    def taken(self, key: str) -> bool:
        if super().taken(key):
            return True
        if key == "tab":
            self.app.turn(1)
        return key == "tab" or self.app.board.display and self.app.board.key(key)

    def take(self, send: bool) -> None:
        self.app.take(send)

    def tell(self, words: str) -> None:
        self.app.flash(words, 5)


def while_open(job):
    """For what goes on beside the keys: when the app closes, its widgets go first, and that is no error."""
    @functools.wraps(job)
    async def run(self, *args) -> None:
        try:
            await job(self, *args)
        except (NoMatches, IndexError):        # IndexError: there is no screen left
            if self.is_running:
                raise
    return run


class SwarmApp(App[None]):
    CSS = CSS
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+c", "leave", show=False, priority=True), Binding("escape", "stop", show=False),
                Binding("shift+tab", "mode", show=False, priority=True),
                Binding("ctrl+o", "everything", show=False, priority=True), Binding(KEY, "side", show=False, priority=True)]

    def __init__(self, home: Path, folder: Path, client: Client | None = None, own_service: bool = True) -> None:
        super().__init__(ansi_color=True)
        self.home, self.folder, self.client, self.own_service = home, folder, client or Client(), own_service
        self.whole_disk = Path.home().is_relative_to(folder)      # never copied for the agents
        self.kept = Kept(home)
        self.chat, self.started = str(uuid4()), False       # started: swarmd knows it
        self.turns: list[Turn] = []
        self.team: list[dict] = []          # the agents of this swarm, the orchestrator first
        self.picks: dict[str, dict] = {}    # models chosen before swarmd knows the swarm
        self.wishes: str | None = None      # preferences, the same
        self.queue: list[tuple[str, str, list[dict]]] = []      # messages that could not be sent yet, with their ids and files
        self.images: dict[int, tuple[str, bytes]] = {}          # pasted: [Image #1] and so on
        self.names: list[str] = []          # the files of the folder, for @
        self.named_at = 0.0
        self.sources: list[dict] = []
        self.chosen: list[str] = []         # empty: every one
        self.mode = self.tick = 0
        self.everything = self.ready = self.sending = False
        self.note, self.leaving_at = "", 0.0
        self.world: dict | None = None      # what the other views show: GET /world, and swarms in full
        self.details: dict[str, dict] = {}          # rounds, by the id of their job
        self.people: dict[str, dict] = {}           # agents, from GET /agents/{id}
        self.opened: dict[str, bool] = {}   # what the person opened or closed in the graph
        self.project: str | None = None     # the swarm and the agent chosen there
        self.agent: str | None = None
        self.newest = ""                    # when the last message that is shown was written
        self.menu_for: str | None = None    # what the open menu chooses: a command, or its argument
        self.program: Program | None = None         # what runs, or ran last, on this computer
        self.program_view: Static | None = None
        self.program_state: tuple = ()
        self.launching = False
        self.asking: Suggestion | None = None       # the command the open menu is about
        self.asked_with = ""                        # the message that led to it

    # ---------------------------------------------------------------- the screen

    def compose(self) -> ComposeResult:
        with Split():
            with VerticalScroll(id="feed", classes="beside", can_focus=False):
                yield Static(self.header(), id="head")
            yield Board()
        with Horizontal(id="ask"):
            yield Static(PROMPT)
            yield ChatPrompt(id="prompt", placeholder="What should the swarm do?")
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
                               "Agents work on a copy. Results go into this folder unless they fail their checks; /undo takes them out.", MUTED))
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
            line.append(" (shift+tab to cycle)" if self.size.width >= NARROW else "", MUTED)
            line.append(" · esc to stop" if self.working() and not self.board.display else " · / for commands", MUTED)
            if self.program and self.program.going:
                line.append(f" · {self.program.url or 'your program'} {'runs' if self.program.url else 'was started'}", GREEN)
            if n := len(self.queue) + sum(t.state == "waiting" and t.pending for t in self.turns):
                line.append(f" · {n} waiting", MUTED)
            new = 0 if self.board.display else self.board.news(self.said())
            line.append(" · ", MUTED).append_text(link(f"{KEY} {'closes ' if self.board.display else ''}messages", "app.side", SAND))
            line.append(f" {new} new" if new else "", GREEN).append(" · tab for agents and graph", MUTED)
        self.query_one("#foot", Static).update(line)
        if self.board.display:
            self.board.show(self.said())

    # ---------------------------------------------------------------- the messages beside the chat

    @property
    def board(self) -> Board:
        return self.screen_stack[0].query_one(Board)

    def said(self) -> list[tuple[str, dict, dict]]:
        """Everything that was said in the rounds that are shown, the oldest first."""
        known = {a["id"]: (feed.clean(a["name"], 40), feed.tint(a["name"])) for a in self.team}     # one that hands over may have no turn there
        return [(f"{t.job}/{m['id']}", t.detail | {"called": known}, m) for t in self.turns if t.job for m in t.detail.get("messages", [])]

    def action_side(self) -> None:
        """Open or close the column on the right of what is in front."""
        if len(self.screen_stack) == 1:
            self.board.toggle()
            self.draw_foot()
        elif isinstance(self.screen, Panel):
            self.screen.action_side()

    def add(self, what, classes: str = "") -> Static:
        view, box = Static(what, classes=classes, markup=False), self.query_one("#feed", VerticalScroll)
        box.mount(view)
        self.bottom()
        return view

    def bottom(self) -> None:
        box = self.query_one("#feed", VerticalScroll)
        box.anchor()
        box.scroll_end(animate=False)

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

    def show(self, view: str, project: str | None = None) -> None:
        """Go to a view; the chat is always underneath."""
        while len(self.screen_stack) > 1:
            self.pop_screen()
        if view != "chat":
            self.push_screen(Agents() if view == "agents" else Graph(project))

    def action_turn(self, by: int) -> None:
        self.turn(by)

    def turn(self, by: int) -> None:
        names = [name for name, _ in VIEWS]
        bar = next((s.query_one(Bar).here for s in reversed(self.screen_stack) if s.query(Bar)), "chat")
        self.show(names[(names.index(bar) + by) % len(names)])

    async def load_world(self) -> None:
        self.world = await self.client.get("/world")

    async def load_agent(self, agent: str) -> None:
        self.people[agent] = await self.client.get(f"/agents/{agent}")

    async def load_swarm(self, project: str) -> None:
        """All there is to know of a swarm: its latest round, and the last one of each agent."""
        if s := next((s for s in self.world["swarms"] if s["id"] == project), None) if self.world else None:
            await asyncio.gather(*(self.load_detail(job) for job in {s["job_id"], *(a["job_id"] for a in s["agents"])}))

    async def load_detail(self, job: str) -> None:
        """One round in full; a finished one does not change any more."""
        if self.details.get(job, {}).get("state") != "closed":
            self.details[job] = await self.client.get(f"/jobs/{job}/detail")

    # ---------------------------------------------------------------- the service

    @work(group="service", exclusive=True)
    @while_open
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
        try:
            await self.go_on()
        except ApiError as e:
            self.say(f"What this swarm did before could not be read: {e}", AMBER)
        self.ready = True                   # only now: a message sent before would not find the swarm of this folder
        self.draw_head()
        if not self.sources:
            self.say("Connect your first agent: type /login")
        await self.send_next()

    async def go_on(self) -> None:
        """A folder has one swarm, so opening the app again goes on with it."""
        if self.whole_disk or self.started:
            return
        chats = [c for c in (await self.client.get("/chats"))["chats"] if c["folder"] == str(self.folder.resolve())]
        if chats:
            await self.open_chat(chats[0]["id"])

    async def open_chat(self, chat: str) -> None:
        kept = await self.client.get(f"/chats/{chat}")
        said = [m for m in kept["messages"] if m["position"] > kept["fresh_from"] and m["state"] != "dropped"]
        self.chat, self.started, self.team, self.project = kept["id"], True, kept["agents"], kept["id"]
        self.newest = max((m["at"] for m in kept["messages"]), default="")
        first = max(0, len(said) - SHOWN)
        rounds: list[Turn] = []
        for at in range(len(said) - 1, -1, -1):
            # what is not in the folder yet may need the results before it, so those are read too
            if at < first and not ((t := next((t for t in rounds if t.patch), None)) and not t.applied and t.facts.get("ahead", True)):
                break
            turn = self.turn_of(said[at], Static("", markup=False))
            if turn.job:
                await self.read(turn)
            rounds.insert(0, turn)
        if len(rounds) < len(said):
            self.say(f"{len(said) - len(rounds)} earlier messages are in the web app: /web", MUTED)
        for turn in rounds:
            self.echo(turn)
            self.turns.append(turn)
            self.draw(turn)
        if rounds:
            others = [a["name"] for a in self.team if a["kind"] == "worker"]
            self.board.seen.update(key for key, _, _ in self.said())        # not news
            self.say("This is the swarm of this folder" + (f", with {', '.join(others[-6:])}" if others else "") + ". /new starts anew.", MUTED)
        self.draw_foot()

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

    def turn_of(self, m: dict, view: Static) -> Turn:
        return Turn(m["text"], view, m["id"], m["state"], m["to_name"], m["job_id"], m["facts"], given=m.get("files", []), applied=m["job_id"] in self.kept.applied())

    def echo(self, turn: Turn) -> None:
        """The message as it was written, and room for what comes of it."""
        to = f"@{turn.to} " if turn.to else ""
        self.add(Text.assemble((f"{PROMPT} ", MUTED), (feed.clean(to), f"bold {feed.tint(turn.to)}" if to else ""), feed.clean(turn.text), *feed.with_files(turn.given)), "mine")
        self.query_one("#feed", VerticalScroll).mount(turn.view)
        self.bottom()

    def addressed(self, text: str) -> tuple[str, dict | None]:
        """@Flint use tabs: the message, and the agent it is for."""
        member, rest = None, ""
        for a in sorted(self.team, key=lambda a: len(a["name"])):       # a name can have several words; the longest one that fits counts
            said, after = text[1:len(a["name"]) + 1], text[len(a["name"]) + 1:]
            if text.startswith("@") and said.lower() == a["name"].lower() and after.lstrip(",:").startswith(" "):
                member, rest = a, after.lstrip(",:")
        return (rest.strip(), None if member["kind"] == "orchestrator" else member) if member and rest.strip() else (text, None)

    @on(Prompt.Sent)
    async def sent(self, event: Prompt.Sent) -> None:
        self.prompt.remember(event.text)
        if event.text.startswith("/") and event.text[1:].split(None, 1)[:1] and "/" not in event.text[1:].split(None, 1)[0]:
            self.add(Text.assemble((f"{PROMPT} ", MUTED), feed.clean(event.text)), "mine")
            await self.command(*event.text[1:].split(None, 1))
            return
        if hint := NOT_HERE.fullmatch(event.text):
            agent, name = hint[1], hint[2]
            self.add(Text.assemble((f"{PROMPT} ", MUTED), feed.clean(event.text)), "mine")
            self.say("That is a command for a normal terminal, so it was not given to the swarm. "
                     + (f"Here, type /login {agent}{' ' + name if name else ''}" if agent else "Here, type / to see what there is."), AMBER)
            return
        if running.asked_to_run(event.text) and not self.working() and not self.queue and (what := self.suggestion()):
            self.add(Text.assemble((f"{PROMPT} ", MUTED), feed.clean(event.text)), "mine")
            self.ask_to_run(what, message=event.text)
            return
        try:
            files = await self.gather(event.text)
        except attach.AttachError as e:
            self.flash(str(e), 6)
            if not self.prompt.text:        # nothing is lost; else it is one key up
                self.prompt.fill(event.text)
            return
        self.queue.append((event.text, str(uuid4()), files))
        if not self.ready and not self.starting():
            self.connect_service()
        await self.send_next()
        self.draw_foot()

    def add_image(self, name: str, data: bytes) -> str:
        """Keep a pasted image, and what stands for it in a message."""
        before = [int(n) for t in self.turns for n in attach.IMAGE.findall(t.text)]
        nth = max([0, *before, *self.images]) + 1
        self.images[nth] = name, data
        return f"[Image #{nth}]"

    async def gather(self, text: str) -> list[dict]:
        return await asyncio.to_thread(attach.gather, text, self.folder, self.images, not self.whole_disk)

    def files_for(self, prompt: Prompt) -> list[tuple[str, str, str]]:
        """What the menu offers for the path that is typed after @. The folder is read again now and then, beside the keys."""
        typed = prompt.typing()
        if typed is None:
            return []
        if not self.whole_disk and not typed.startswith(attach.ELSEWHERE) and time.monotonic() - self.named_at > NAMES_S:
            self.named_at = time.monotonic()
            self.read_names(prompt)
        if self.whole_disk and not typed.startswith(attach.ELSEWHERE):
            typed = "./" + typed
        found = [] if attach.whole(typed, self.names, self.folder) else attach.offers(typed, self.names, self.folder)
        return [(f, feed.clean(f, 300), "") for f in found]

    @work(group="names", exclusive=True)
    async def read_names(self, prompt: Prompt) -> None:
        names = await asyncio.to_thread(attach.in_project, self.folder)
        if names != self.names and self.is_running:
            self.names = names
            if prompt.is_attached and prompt.typing() is not None:
                prompt.post_message(TextArea.Changed(prompt))

    async def send_next(self) -> None:
        """Hand the messages to swarmd, which knows whether one starts at once, waits, or reaches an agent at work."""
        if not self.ready or self.sending:
            return
        self.sending = True
        try:
            while self.queue:
                if not self.sources:
                    self.queue.clear()
                    self.say("No agent is connected yet. Type /login first, then send it again.", AMBER)
                    return
                (text, mid, files), (words, to) = self.queue[0], self.addressed(self.queue[0][0])
                turn = Turn(words, Static(Text("Sending", MUTED), markup=False), mid, "waiting", to["name"] if to else None, given=files)
                if not any(t.id == mid for t in self.turns):
                    self.echo(turn)
                    self.turns.append(turn)
                try:
                    await self.send(words, mid, to["id"] if to else None, files)
                except ApiError as e:
                    if e.status is None:        # it stays in the queue, and with its id it is never two messages
                        self.ready = False
                        self.flash("Pebble Swarm does not answer. Your message is sent when it is back", 4)
                        return
                    turn = next(t for t in self.turns if t.id == mid)
                    turn.state, turn.facts = "failed", {"failed": str(e)}
                    self.draw(turn)
                self.queue.pop(0)
        finally:
            self.sending = False
            self.draw_foot()

    async def send(self, text: str, mid: str, to: str | None, files: list[dict]) -> None:
        body = {"text": text, "strategy": MODES[self.mode][0], "sources": self.chosen or None, "message_id": mid, "to": to, **({"files": files} if files else {})}
        if self.started:
            if any(t.job in self.kept.untold() for t in self.turns):
                await self.tell_folder()
            r = await self.client.post(f"/chats/{self.chat}/messages", body)
        else:
            r = await self.client.post("/chats", body | {"id": self.chat, "folder": None if self.whole_disk else str(self.folder)} | ({"picks": [
                {"who": who, "model": f"{p['on']}/{p['model']}", "effort": p.get("effort", "")} for who, p in self.picks.items()]} if self.picks else {})
                                       | ({"preferences": self.wishes} if self.wishes is not None else {}))
            self.wishes = None
            if n := r.get("too_large"):
                self.say(f"{n} large file{'s' * (n != 1)} that git does not track {'are' if n != 1 else 'is'} not in the agents' copy: "
                         "all together the folder is too large for this computer now", AMBER)
        self.chat, self.started, self.project, self.agent = r["id"], True, r["id"], None
        turn = next(t for t in self.turns if t.id == mid)
        turn.job, turn.state = r["job_id"], r["state"]
        self.draw(turn)

    @work(group="follow", exclusive=True)
    @while_open
    async def follow(self) -> None:
        """Ask how the swarm is doing, for as long as the app is open."""
        quiet = 0
        while True:
            await asyncio.sleep(POLL_S)
            busy = any(t.working or t.pending for t in self.turns)
            quiet = 0 if busy else quiet + 1
            try:
                if not self.ready and self.queue and not self.starting():
                    self.ready = await self.client.up()
                    await self.send_next()
                if not self.started or self.sending or not busy and quiet % LISTEN:
                    continue
                await self.listen()
                for turn in [t for t in self.turns if t.working]:
                    await self.refresh_turn(turn)
                    if not turn.working:
                        await self.put_in_folder(turn)
                        self.offer(turn)
                if self.note == "Reconnecting":
                    self.note = ""
            except ApiError:
                self.note = "Reconnecting"
            self.draw_foot()

    async def listen(self) -> None:
        """What became of the messages, and those written elsewhere: on an agent's page or in another window."""
        turns = self.turns
        kept = await self.client.get(f"/chats/{self.chat}")
        if turns is not self.turns or self.sending:         # this was asked before /new, or before a message went out
            return
        self.team, known = kept["agents"], {t.id: t for t in self.turns}
        for m in kept["messages"]:
            if turn := known.get(m["id"]):
                if (turn.state, turn.job) != (m["state"], m["job_id"]):
                    turn.state, turn.job, turn.facts = m["state"], m["job_id"], m["facts"]
                    self.draw(turn)
                turn.facts = m["facts"] or turn.facts
            elif m["position"] > kept["fresh_from"] and m["at"] > self.newest and m["state"] != "dropped":
                turn = self.turn_of(m, Static("", markup=False))
                self.echo(turn)
                self.turns.append(turn)
                self.draw(turn)
        self.newest = max([self.newest, *(m["at"] for m in kept["messages"])])

    async def read(self, turn: Turn) -> None:
        d = await self.client.get(f"/jobs/{turn.job}/detail")
        digest = feed.result_digest(d)
        if digest and turn.patch is None:
            turn.patch = await self.client.patch(turn.job or "", digest)
            if beside := feed.beside(d):
                turn.documents, turn.wrote = await self.client.patch(turn.job or "", beside["digest"]), turn.job in self.kept.documents()
                turn.patch = patches.without(turn.patch, beside["paths"])
            turn.files = await asyncio.to_thread(patches.changes, turn.patch)
        turn.detail = d

    async def refresh_turn(self, turn: Turn) -> None:
        await self.read(turn)
        self.draw(turn)

    def needs(self, turn: Turn) -> list[Turn]:
        """The earlier results that this one builds on and that are not in the folder, the oldest first."""
        out: list[Turn] = []
        while turn.facts.get("ahead", True):
            before = next((t for t in reversed(self.turns[:self.turns.index(turn)]) if t.patch and feed.in_base(t.detail)), None)
            if before is None or before.applied:
                break
            out.insert(0, before)
            turn = before
        return out

    async def put_in_folder(self, turn: Turn) -> None:
        """A result goes into the folder, also if not everything is proven, unless the user wants to be asked. One that failed
        or was not checked to the end, or that needs an earlier result they do not have, waits for /apply."""
        if turn.job in self.kept.applied():         # another window was faster
            turn.applied = True
        await self.put_documents(turn)
        for t in self.turns:                        # what they say about /apply was meant for the last one
            if t.patch and not t.applied and t.detail:
                self.draw(t)
        if not turn.patch or turn.applied or not feed.goes_in(turn.detail) or self.whole_disk or self.kept.ask:
            pass
        elif self.needs(turn):
            turn.problem = "it builds on an earlier result that is not there either"
        elif patches.makes_links(turn.patch):
            turn.problem = "it creates links to other places. Look at /diff first"
        else:
            await self.put([turn])
        self.draw(turn)

    async def put_documents(self, turn: Turn) -> None:
        """The design or plan of a round whose result waits or failed: it is no work that could be wrong, and the next round has it."""
        turn.wrote = turn.wrote or turn.job in self.kept.documents()
        if not turn.documents or turn.wrote or turn.applied or self.whole_disk or self.kept.ask or self.needs(turn):
            return
        try:
            await asyncio.to_thread(patches.apply, self.folder, [turn.documents])
        except (patches.ApplyError, OSError):
            return                  # /apply says why, and /plans where else it is
        self.wrote([turn])
        await self.tell_folder()

    def wrote(self, turns: list[Turn]) -> None:
        for t in turns:
            if t.documents and t.job:
                t.wrote = True
                try:
                    self.kept.wrote(t.job)
                except OSError as e:
                    self.say(f"Pebble Swarm could not note this for the next time: {e.strerror}", AMBER)

    async def put(self, turns: list[Turn]) -> bool:
        try:
            await asyncio.to_thread(patches.apply, self.folder, [x for t in turns for x in ((b"" if t.wrote else t.documents or b""), t.patch or b"")])
        except (patches.ApplyError, OSError) as e:
            turns[-1].problem = f"{feed.clean(e, 300)}. Your files are not as they were when the swarm began with this"
            return False
        for t in turns:
            t.applied, t.problem = True, ""
        self.wrote(turns)
        self.remember(turns, True)
        await self.tell_folder()
        return True

    async def tell_folder(self) -> None:
        """The swarm looks at the folder again, and hears which results were put in or taken out since it was told last."""
        mine = {t.job for t in self.turns if t.job}
        said = {job: there for job, there in self.kept.untold().items() if job in mine}
        try:
            await self.client.post(f"/chats/{self.chat}/folder", {"applied": [j for j, there in said.items() if there],
                                                                  "undone": [j for j, there in said.items() if not there]})
            self.kept.told(said)
        except (ApiError, OSError):
            pass            # it looks again before the next round, and hears it then

    def remember(self, turns: list[Turn], applied: bool) -> None:
        try:
            self.kept.mark([t.job for t in turns if t.job], applied)
        except OSError as e:
            self.say(f"Pebble Swarm could not note this for the next time: {e.strerror}", AMBER)

    def draw(self, turn: Turn) -> None:
        stay_at_end(self.query_one("#feed", VerticalScroll))
        turn.view.update(feed.fate(turn.state, turn.to or ORCHESTRATOR, turn.facts) if turn.job is None else
                         feed.swarm(turn.detail, tick=self.tick, everything=self.everything, files=turn.files, applied=turn.applied,
                                    problem=turn.problem, facts=turn.facts, folder=not self.whole_disk, newest=turn is self.latest(), wrote_in=turn.wrote))

    def latest(self) -> Turn | None:
        """The last one with a result: what /diff, /shots and /apply are about."""
        return next((t for t in reversed(self.turns) if t.patch), None)

    def animate(self) -> None:
        if not self.is_running:         # it closes
            return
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
        self.query_one("#feed").refresh()
        self.flash("Every step is shown" if self.everything else "Only the latest steps are shown")

    async def action_stop(self) -> None:
        if self.query_one("#menu").display:
            self.close_menu()
        elif self.board.display:
            self.action_side()
        elif self.working() or any(t.pending for t in self.turns):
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
        elif self.prompt.typing() is not None:
            agents = [(a["name"], f"@{a['name']}", "gives the work to the others" if a["kind"] == "orchestrator" else
                       "working now: it hears you at once" if a["working"] else feed.clean(a["source"], 60))
                      for a in self.team if text.startswith("@") and not any(c.isspace() for c in text) and a["name"].lower().startswith(text[1:].lower())]
            called = {a[0] for a in agents}
            self.show_menu("@", agents + [f for f in self.files_for(self.prompt) if f[0] not in called])
        elif self.menu_for in ("", "@"):
            self.close_menu()
        elif self.menu_for and text:
            self.close_menu()

    def open_menu(self, choosing: str, rows: list[tuple[str, str]]) -> None:
        self.show_menu(choosing, [(name, f"/{name}" if choosing == "" else name, about) for name, about in rows])

    def show_menu(self, choosing: str, rows: list[tuple[str, str, str]]) -> None:
        self.prompt.offer(rows)
        self.menu_for = choosing if rows else None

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
        if choosing == "@":
            self.prompt.complete(name)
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
                          f"up to {s['max_parallel']} at once" if s["max_parallel"] else "any number at once", Text(state if s["name"] in used else f"{state}, not used", colour))
        self.add(table)

    async def state_of(self, s: dict) -> tuple[str, str]:
        if s["blocked_until"]:
            return "limit reached or signed out; waiting", AMBER
        if not s["key_loaded"]:
            return "its API key is missing", RED
        if s["kind"] == "subscription" and not (await self.client.post(f"/sources/{s['name']}/check"))["logged_in"]:
            return f"not signed in: /login {s['agent']} {s['name']}", RED
        return "ready", GREEN

    async def do_model(self, rest: str) -> None:
        """/model asks for everything; /model Flint asks for the model; /model orchestrator opus high asks nothing."""
        if not self.ready:
            self.say("Pebble Swarm is still starting. Try again in a moment.", AMBER)
            return
        name, *more = rest.split() or [""]
        chat = self.chat if self.started else None
        kinds, kept = await self.models(chat)
        if not kinds:
            self.say("Connect an agent first: type /login")
            return
        who = {"orchestrator": "orchestrator", "": ""} | {k["id"]: k["id"] for k in kinds} | {
            a["name"].lower(): a["id"] for a in kept["agents"] if a["kind"] == "worker"}
        for n in who:           # a name that the person gave can have several words
            if " " in n and f"{rest.lower()} ".startswith(n + " "):
                name, more = n, rest[len(n):].split()
        if name.lower() not in who or len(more) > 2:
            self.say(f"Say whose model, then which one, then the effort if you like: /model orchestrator opus high. You have: {', '.join(n for n in who if n)}", RED)
        elif more:
            await self.set_model(chat, {"who": who[name.lower()], "model": None if more[0] == choose.AUTO else more[0], "effort": "".join(more[1:])}, kept)
        else:
            self.pick_model(chat, who[name.lower()])

    async def do_preferences(self, rest: str) -> None:
        """/preferences shows them; with words they are set for this project, and after a small `all` for all projects; `clear` takes them away."""
        first, *more = rest.split(None, 1) or [""]
        everywhere = first == "all"
        text, chat = "".join(more) if everywhere else rest, self.chat if self.started else None
        if not text:
            kept = await self.client.get(f"/chats/{chat}/preferences") if chat else {"text": self.wishes or "", "all": (await self.client.get("/preferences"))["text"]}
            for where, said in (("This project", kept["text"]), ("All your projects", kept["all"])):
                if said:
                    self.say(f"{where}: {said}")
            if not (kept["text"] or kept["all"]):
                self.say("There are no preferences yet. Say how the orchestrator is to work in this project: /preferences Ask me before adding a package. "
                         "For all your projects: /preferences all Use at most three agents")
            return
        text = "" if text == "clear" else text
        if everywhere or chat:
            text = (await self.client.post("/preferences" if everywhere else f"/chats/{chat}/preferences", {"text": text}))["text"]
        else:
            try:
                text = self.wishes = preferences.cleaned(text)      # it goes with the first message
            except preferences.PreferencesError as e:
                self.say(str(e), RED)
                return
        where = "all your projects" if everywhere else "this project"
        self.say(f"For {where}, from your next message on: {text}" if text else f"Cleared for {where}")

    async def models(self, chat: str | None) -> tuple[list[dict], dict]:
        """The kinds of agents there can be, and the swarm with what is chosen for it."""
        kinds = (await self.client.get("/models"))["kinds"]
        return kinds, await self.client.get(f"/chats/{chat}") if chat else {"agents": [], "picks": self.picks}

    @work(group="model", exclusive=True)
    @while_open
    async def pick_model(self, chat: str | None, who: str = "") -> None:
        """Open the picker over whatever is shown."""
        try:
            kinds, kept = await self.models(chat)
            if any(a["id"] == who and a["kind"] == "orchestrator" for a in kept["agents"]):
                who = "orchestrator"
            if got := await self.push_screen_wait(choose.Picker(kinds, kept["picks"], kept["agents"], who)):
                await self.set_model(chat, got, kept)
        except ApiError as e:
            self.tell_here(str(e), RED)

    async def set_model(self, chat: str | None, got: dict, kept: dict) -> None:
        pick = (await self.client.post(f"/chats/{chat}/model" if chat else "/models", got))["pick"]
        if not chat:
            self.picks = {k: v for k, v in self.picks.items() if k != got["who"]} | ({got["who"]: pick} if pick else {})
        member = next((a for a in kept["agents"] if a["id"] == got["who"]), None)
        name = member["name"] if member else "The orchestrator" if got["who"] == "orchestrator" else f"Every {got['who']} agent"
        self.tell_here(f"{name}: {choose.words(pick)}, from the next turn on" if pick else f"{name}: the model is chosen automatically again", "")

    def tell_here(self, words: str, colour: str) -> None:
        """Where the person is looking."""
        if bars := self.screen.query(Bar):
            bars.first(Bar).hint(words)
        else:
            self.say(words, colour)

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
        turn = self.latest()
        if turn is None or turn.patch is None:
            self.say("There are no changes to show yet")
        else:
            self.push_screen(DiffScreen(turn.patch))

    async def do_plans(self, _: str) -> None:
        """The designs and plans of this project, with all their versions."""
        kept = await self.client.get(f"/chats/{self.chat}/documents") if self.started else {"documents": []}
        if not kept["documents"]:
            self.say("There are no designs or plans yet. Ask for one: brainstorm this with me, or: write a plan")
            return
        for d in kept["documents"]:
            n, last = len(d["versions"]), d["versions"][0]
            self.say(f"{feed.clean(d['path'], 200)} · {n} version{'s' * (n != 1)}, the newest from {last['at'][:16].replace('T', ' ')}" + ("" if d["in_project"] else " · not in the project any more"))
        where = kept["folder"].replace(str(Path.home()), "~", 1)
        self.say(f"All versions are kept in {feed.clean(where, 300)}, which has a git history", MUTED)

    async def do_shots(self, _: str) -> None:
        turn = self.latest()
        shots = (feed.card(turn.detail) or {}).get("shots") if turn else None
        if not turn or not shots:
            self.say("There are no screenshots of the latest result")
            return
        folder = Path(tempfile.mkdtemp(prefix="pebble-swarm-"))
        for x in shots:
            file = folder / f"requirement-{x['n']}.png"
            file.write_bytes(await self.client.shot(turn.job or "", x["digest"]))
            if await asyncio.to_thread(typer.launch, str(file)):
                self.say(f"It could not be opened. It is here: {file}", AMBER)
        self.say(f"{len(shots)} screenshot{'s' * (len(shots) != 1)} of the latest result, opened outside this window")

    async def do_apply(self, rest: str) -> None:
        if rest in ("ask", "auto"):
            self.kept.ask = rest == "ask"
            self.say("Results wait until you type /apply" if self.kept.ask else "Results go into your folder by themselves, unless they fail their checks")
            self.draw_head()
            return
        if rest:
            self.say("Type /apply, /apply ask or /apply auto", RED)
            return
        last = self.latest()
        todo = [*self.needs(last), last] if last and not last.applied else []
        if self.whole_disk:
            self.say("This conversation has no folder. /web lets you download the project.", AMBER)
        elif not todo:
            self.say("There is nothing new to apply")
        else:
            if not await self.put(todo):
                self.say(f"Nothing was changed: {todo[-1].problem}. Send the message again: the swarm then starts from them as they are now.", RED)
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
        await self.tell_folder()
        self.draw(turn)
        self.say("Your folder is as it was before that result" + (", and the design or plan stays" if turn.wrote else "") + ". /apply puts it back.")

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
        """The work, and what waits for it."""
        self.queue.clear()
        waiting, turn = [t for t in self.turns if t.pending and t.id], self.working()
        for t in waiting:
            try:
                await self.client.delete(f"/chats/{self.chat}/messages/{t.id}")
            except ApiError as e:
                if e.status is None:
                    raise           # else it has just started or been told
        if turn:
            await self.client.post(f"/jobs/{turn.job}/cancel")
            self.flash("Stopping the swarm")
        elif not waiting:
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
        good = feed.in_base(turn.detail) or turn.applied or turn.detail.get("reason") == "answered"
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
        if not own and (last := next((t for t in reversed(self.turns) if t.patch and feed.in_base(t.detail)), None)) and not last.applied:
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
            self.queue.append((self.asked_with, str(uuid4()), []))
            self.run_worker(while_open(SwarmApp.send_next)(self))
        else:
            self.say("It was not run", MUTED)

    @work(group="launch")
    @while_open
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
        stay_at_end(self.query_one("#feed", VerticalScroll))
        view.update(running.shown(p, self.tick, self.everything))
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
        if self.whole_disk:
            if self.working():
                self.say("The swarm is still working. Wait for it, or type /stop.", AMBER)
                return
            self.forget(str(uuid4()), started=False)
        else:
            if self.started:
                await self.client.post(f"/chats/{self.chat}/fresh")
            self.forget(self.chat, self.started)
        self.say("Your next message goes to new agents, who know nothing of what was said. The files stay as they are.", MUTED)

    def forget(self, chat: str, started: bool) -> None:
        self.chat, self.started = chat, started
        self.turns = []
        self.queue.clear()
        self.team, self.agent = [], None
        for view in self.query("#feed > Static").results(Static):
            if view.id != "head" and not (view is self.program_view and self.program and self.program.going):
                view.remove()

    async def do_resume(self, rest: str) -> None:
        if not self.whole_disk:
            self.say("A folder has one swarm, and that is the one you see. /new starts anew.")
            return
        if self.working():
            self.say("The swarm is still working. Wait for it, or type /stop.", AMBER)
            return
        chats = [c for c in (await self.client.get("/chats"))["chats"] if c["folder"] is None]
        if not chats:
            self.say("There is no earlier conversation without a folder")
        elif not rest:
            self.open_menu("resume", [(c["id"][:8], feed.clean(c["title"], 80)) for c in chats[:20]])
        elif not (found := next((c for c in chats if c["id"].startswith(rest)), None)):
            self.say(f"There is no conversation {rest}", RED)
        else:
            self.forget(found["id"], started=True)
            await self.open_chat(found["id"])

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
        typer.echo("The swarm goes on. Open pebble-swarm here again to see it and get its files.")
