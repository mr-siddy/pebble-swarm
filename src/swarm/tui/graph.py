"""The graph in the terminal: a tree of boxes that grows from left to right.

Pebble Swarm, its swarms, each a box that is also its orchestrator, their agents, the agents that went on from another
one's changes, and what each agent did. Every level is a column, as wide as what is in it. A branch owns its rows, so no
line ever crosses a box. There is no chance in it: the same swarms always give the same tree."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterator

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style

from swarm.tui import feed
from swarm.tui.logo import shade
from swarm.tui.theme import AMBER, DOT, GREEN, LINE, MUTED, PROMPT, RED, SAND, SPINNER, TEAL

SHOWN = 40              # swarms, the newest
AGENTS = 8              # of one swarm, the last ones that worked
LIT = 12                # frames
ITEMS = 3               # files or commands in one box
ROOT = "pebble-swarm"
GUTTER, TRUNK, RULE = 6, 1, 3       # between two columns: its width, and where the branch and the dotted line are
HEAD = 2                # rows of column titles
WIDTHS = {"root": (16, 20), "swarm": (24, 40), "agent": (24, 40), "work": (24, 48)}     # the least and the most
GROUPS = {"read": "look", "search": "look", "edit": "edit", "run": "run", "other": "run", "test": "test"}


@dataclass
class Row:
    """One line in a box: pieces of text with their colour and whether they are bold, and one at the right end."""
    parts: list[tuple[str, str | None, bool]]
    right: str = ""
    loose: bool = False             # changes all the time, so the column does not follow its length


@dataclass
class Node:
    id: str
    kind: str                       # root, swarm, agent or work
    colour: str
    rows: list[Row]
    level: int = 0
    parent: "Node | None" = None
    swarm: str = ""
    agent: str = ""                 # in the box of a swarm: its orchestrator
    step: str | None = None         # the newest one in a box of work
    asked: str = ""                 # what the person wrote, on up to three lines
    above: str = ""                 # words in the upper and the lower edge
    below: str = ""
    busy: bool = False
    kids: list["Node"] = field(default_factory=list)
    hidden: int = 0                 # what opening it would show
    # where it is, in rows from the top of the tree
    lines: list[Row] = field(default_factory=list)
    top: int = 0                    # the rows of its branch
    tall: int = 0
    y: int = 0
    at: float = 0.0                 # y, but moving there
    grown: float = 1.0
    lit: int = 0                    # something new came: it shines for some frames

    @property
    def h(self) -> int:
        return len(self.lines) + 2

    def all(self) -> Iterator["Node"]:
        yield self
        for k in self.kids:
            yield from k.all()


# ---------------------------------------------------------------- what the tree shows


def _one(text: object, limit: int = 400) -> str:
    return " ".join(feed.clean(text, limit).split())


def _s(n: int, what: str) -> str:
    return f"{n} {what}{'s' * (n != 1)}"


def shown(world: dict) -> list[dict]:
    """The swarms, the one that was active last first."""
    return world["swarms"][-SHOWN:][::-1]


def is_open(s: dict, world: dict, opened: dict[str, bool]) -> bool:
    """Swarms that work and the newest one are open, until the person says otherwise."""
    return opened.get(s["id"], s["state"] != "closed" or s is world["swarms"][-1])


def tree(world: dict, details: dict[str, dict], opened: dict[str, bool]) -> Node | None:
    if not world["swarms"]:
        return None
    swarms = shown(world)
    total, busy = world["total"], sum(s["state"] != "closed" for s in world["swarms"])
    root = Node(ROOT, "root", SAND, [Row([("Pebble Swarm", None, True)]),
                                     Row([(_s(total, "swarm") if total == len(swarms) else f"newest {len(swarms)} of {total}", MUTED, False)])],
                busy=busy > 0)
    for s in swarms:
        _swarm(root, s, world, feed.whole(s, details), opened)
    last = 1 + max((n.level for n in root.all() if n.kind == "agent"), default=1)
    for n in root.all():
        if n.kind == "work":
            n.level = last
    return root


def _add(parent: Node, n: Node) -> Node:
    n.parent, n.level = parent, parent.level + 1
    parent.kids.append(n)
    return n


def _swarm(root: Node, s: dict, world: dict, d: dict | None, opened: dict[str, bool]) -> None:
    busy, (mark, colour, words) = s["state"] != "closed", feed.doing(s)
    boss = next((a for a in s["agents"] if a["role"] == "route"), None)
    team = [a for a in s["agents"] if a is not boss]
    live = busy and d is not None
    about = Row([(feed.orchestrator(d) if live else words, colour, False)], feed.age(s, s.get("now") or world["now"]), loose=live)
    n = _add(root, Node(s["id"], "swarm", colour, [Row([(f"{mark} ", colour, True), (_one(feed.project(s)), None, True)]), about], swarm=s["id"],
                        agent=boss["id"] if boss else "", busy=busy, above="orchestrator" if boss or busy else ""))
    if not is_open(s, world, opened):
        n.hidden = len(team)
        return
    n.asked = _one(s["rounds"][-1]["text"]) if s.get("chat_id") else _one((d or {}).get("goal"))
    full = {a["id"]: a for a in feed.agents(d)} if d else {}
    if boss and boss["id"] in full and (used := _tokens(full[boss["id"]])):
        n.rows.append(used)
    if len(team) > AGENTS:
        n.below = f"{len(team) - AGENTS} earlier agents"
        team = sorted(sorted(team, key=lambda a: a["ended_at"] or "~")[-AGENTS:], key=team.index)       # those that work are the last
    boxes: dict[str, Node] = {}
    for brief in team:
        a = full.get(brief["id"])
        box = _agent(s["id"], d, a, opened, brief["job_id"] == s["job_id"]) if d and a else _brief(s["id"], brief)
        by = boxes.get(brief.get("built_on") or "")
        if by:
            name = _one(next(b["name"] for b in team if b["id"] == brief["built_on"]), 40)
            box.above = f"{'checks' if d and a and feed.checks(d, a) else 'builds on'} {name}"
        if len(parts := brief.get("joins") or []) > 1:
            box.above = "joins " + ", ".join(_one(b["name"], 40) for b in s["agents"] if b["id"] in parts)
        boxes[brief["id"]] = _add(by or n, box)
    for box in boxes.values():      # its own work first, then who went on from it
        box.kids.sort(key=lambda k: k.kind != "work")


def _tokens(a: dict) -> Row | None:
    v, running = a.get("vitals") or {}, a["state"] == "running"
    if not (v.get("input") or v.get("output")):
        return None
    limit = v.get("compact_at") or v.get("window")
    return Row([(f"↑{feed.many(v.get('input', 0))} ↓{feed.many(v.get('output', 0))}", MUTED, False)],
               f"{min(100, 100 * v.get('context', 0) // limit)}% full" if limit and running else "", loose=running)


def _brief(swarm: str, a: dict) -> Node:
    """An agent before its swarm was read in full."""
    colour, state = feed.tint(a["name"]), {"running": "working", "lost": "stopped"}.get(a["state"], "finished")
    return Node(f"{swarm}/{a['id']}", "agent", colour, [Row([(f"{DOT} ", colour, True), (_one(a["name"], 40), colour, True)]),
                Row([(_one(a["source"], 60), MUTED, False)]), Row([(state, MUTED, False)])], swarm=swarm, agent=a["id"], busy=a["state"] == "running")


def _agent(swarm: str, d: dict, a: dict, opened: dict[str, bool], now_in: bool) -> Node:
    """`now_in`: it is in the latest round."""
    colour, running, steps = feed.tint(a.get("name")), a["state"] == "running", a.get("steps") or []
    words, tone = feed.verdict(d, a)
    words = words.removeprefix("its ")
    taken = now_in and bool(a["patch_digest"]) and a["patch_digest"] == feed.result_digest(d)
    who = [feed.program(d, a), _one(a["source"], 60), "planning" if a["role"] == "plan" else ""]
    now = Row([(_one(feed.step(steps[-1]).plain), MUTED, False)], loose=True) if running and steps else Row([(words, tone, False)])
    n = Node(f"{swarm}/{a['id']}", "agent", colour,
             [Row([(f"{DOT} ", colour, True), (_one(a.get("name") or "Agent", 40), colour, True)], feed.lasted(d, a)),
              Row([(" · ".join(x for x in who if x), MUTED, False)]), now],
             swarm=swarm, agent=a["id"], busy=running, below="the result" if taken else "")
    if used := _tokens(a):
        n.rows.insert(2, used)
    work = _work(n, steps)
    if opened.get(n.id, running or taken):
        for w in work:
            _add(n, w)
    else:
        n.hidden = len(work)
    return n


def _work(of: Node, steps: list[dict]) -> list[Node]:
    """What an agent did, in up to four boxes: looked at, edited, ran, tested. The newest lines are shown."""
    groups: dict[str, dict[object, dict]] = {}
    for i, s in enumerate(steps):
        if s["kind"] != "say":
            group = groups.setdefault(GROUPS.get(s["kind"], "run"), {})
            key = i if s["kind"] == "test" else (s["kind"], s["text"])      # a file counts once, a test each time
            group.pop(key, None)
            group[key] = s
    out = []
    for what, found in groups.items():
        all_, going = list(found.values()), any(s["ok"] is None for s in found.values()) and of.busy
        files = all(s["kind"] == "read" for s in all_)
        title = {"look": f"Read {_s(len(all_), 'file')}" if files else f"Looked at {_s(len(all_), 'thing')}",
                 "edit": f"Edited {_s(len(all_), 'file')}", "run": f"Ran {_s(len(all_), 'command')}",
                 "test": "Testing" if len(all_) == 1 and going else "Tested once" if len(all_) == 1 else f"Tested {len(all_)} times"}[what]
        last = all_[-1]["ok"]
        colour = of.colour if what != "test" or last is None else GREEN if last else RED
        rows = [_item(s) for s in all_[-ITEMS:]]
        if len(all_) > ITEMS:
            rows.insert(0, Row([(f"{len(all_) - ITEMS} earlier", MUTED, False)]))
        out.append(Node(f"{of.id}/{what}", "work", colour, rows, swarm=of.swarm, agent=of.agent, step=str(all_[-1]["id"]), above=title, busy=going))
    return out


def _item(s: dict) -> Row:
    text, detail = _one(s["text"]), _one(s.get("detail"), 160)
    tone = AMBER if s["ok"] is None else RED if s["ok"] is False else GREEN
    if s["kind"] == "test":
        mark = "…" if s["ok"] is None else "✗" if s["ok"] is False else "✓"
        return Row([(f"{mark} ", tone, True), (detail or text, None, False)])
    if s["kind"] in ("read", "edit"):
        text = text.rsplit("/", 1)[-1]
    elif s["kind"] == "search":
        text = f"search: {text}"
    if s["ok"] is False:
        return Row([(text, None, False)], "failed")
    return Row([(text, None, False)], detail if s["kind"] == "edit" else "")


# ---------------------------------------------------------------- where the boxes are


def wrap(text: str, width: int, most: int) -> list[str]:
    """Lines of at most `width` cells; the last one ends in … if something is left."""
    out, words = [""], text.split()
    for i, word in enumerate(words):
        longer = f"{out[-1]} {word}".strip()
        if cell_len(longer) <= width or not out[-1]:
            out[-1] = longer
        elif len(out) == most:
            out[-1] = f"{out[-1]} {' '.join(words[i:])}"
            break
        else:
            out.append(word)
    return [clip(line, width) for line in out]


def clip(text: str, width: int) -> str:
    if cell_len(text) <= width:
        return text
    out = ""
    for c in text:
        if cell_len(out + c) > width - 1:
            break
        out += c
    return out.rstrip() + "…" if width > 0 else ""


class Layout:
    def __init__(self) -> None:
        self.root: Node | None = None
        self.nodes: dict[str, Node] = {}        # from top to bottom, each before its kids
        self.xs: list[int] = []                 # of each level, and how wide it is
        self.widths: list[int] = []
        self.w = self.h = 0

    def show(self, root: Node | None, room: int) -> None:
        """Take over a new tree. Boxes that were there move to their new place; new ones grow, the left ones first."""
        old, self.root = self.nodes, root
        self.nodes = {n.id: n for n in root.all()} if root else {}
        if not root:
            return
        self.measure(room)
        self._place(root, 0)
        first = min((n.level for n in self.nodes.values() if n.id not in old), default=0)
        for n in self.nodes.values():
            if was := old.get(n.id):
                n.at, n.grown, n.lit = was.at, was.grown, was.lit
                if n.kind == "work" and n.rows != was.rows:
                    n.lit = LIT
            else:
                n.at, n.grown = n.y, -0.5 * (n.level - first)

    def measure(self, room: int) -> None:
        """Each column gets the width of what is in it; if all do not fit, every one gives a part of what it can."""
        levels = 1 + max(n.level for n in self.nodes.values())
        least, want = [0] * levels, [0] * levels
        for n in self.nodes.values():
            low, high = WIDTHS[n.kind]
            need = max([28 if r.loose else sum(cell_len(p[0]) for p in r.parts) + (cell_len(r.right) + 2 if r.right else 0) for r in n.rows]
                       + [min(cell_len(n.asked), 34)] + [cell_len(t) + 2 for t in (n.above, n.below) if t]) + 4
            least[n.level], want[n.level] = low, max(want[n.level], low, min(need + need % 2, high))
        spare, over = sum(want) - sum(least), sum(want) + GUTTER * (levels - 1) + 2 - room
        if over > 0 and spare:
            want = [w - min(w - low, -(-(w - low) * over // spare)) for w, low in zip(want, least)]
        self.widths, self.xs = want, [1 + sum(want[:i]) + GUTTER * i for i in range(levels)]
        self.w = self.xs[-1] + want[-1] + 1
        for n in self.nodes.values():
            n.lines = list(n.rows)
            if n.asked:
                lines = wrap(n.asked, want[n.level] - 6, 3)
                n.lines[1:1] = [Row([(f"{PROMPT} " if not i else "  ", MUTED, False), (t, None, False)]) for i, t in enumerate(lines)]

    def _place(self, n: Node, top: int) -> None:
        n.top, at = top, top
        for before, k in zip([None, *n.kids], n.kids):
            if before and (before.kids or k.kids or k.kind == "agent"):
                at += 1
            self._place(k, at)
            at += k.tall
        n.tall = max(at - top, n.h)
        if n.kids:
            down = (n.tall - (at - top)) // 2       # few kids stand in the middle of a tall box
            if down:
                for k in n.kids:
                    self._down(k, down)
            n.y = min(max((self.mid(n.kids[0]) + self.mid(n.kids[-1])) // 2 - n.h // 2, top), top + n.tall - n.h)
        else:
            n.y = top
        self.h = max(self.h, top + n.tall) if n.parent else n.tall

    def _down(self, n: Node, by: int) -> None:
        for k in n.all():
            k.top, k.y = k.top + by, k.y + by

    @staticmethod
    def mid(n: Node) -> int:
        return n.y + n.h // 2

    def step(self) -> bool:
        """Move everything a little; whether something still moves."""
        moving = False
        for n in self.nodes.values():
            if n.at != n.y:
                n.at = n.y if abs(n.y - n.at) < 1 else n.at + (n.y - n.at) * 0.45
                moving = True
            if n.grown < 1:
                n.grown, moving = min(1.0, n.grown + 0.25), True
            if n.lit:
                n.lit, moving = n.lit - 1, True
        return moving

    def settle(self) -> None:
        while self.step():
            pass

    def beside(self, chosen: str, dx: int, dy: int) -> str:
        """The next box in a direction: its parent, the nearest of its kids, or the next one in its column."""
        n = self.nodes[chosen]
        if dx < 0:
            return n.parent.id if n.parent else chosen
        if dx > 0:
            return min(n.kids, key=lambda k: abs(self.mid(k) - self.mid(n))).id if n.kids else chosen
        column = [m.id for m in self.nodes.values() if m.level == n.level]
        return column[min(max(column.index(chosen) + dy, 0), len(column) - 1)]


# ---------------------------------------------------------------- how it is drawn


@lru_cache(4096)
def _style(fg: str | None, bg: str | None = None, bold: bool = False) -> Style:
    return Style(color=fg, bgcolor=bg, bold=bold or None)


@lru_cache(256)
def _bright(colour: str) -> str:
    return shade(colour, 0.45)


CHOSEN, ON_CHOSEN = "#45423a", "#f4efe2"
THIN, THICK = "╭─╮│╰╯├┤", "┏━┓┃┗┛┣┫"
# where a line goes from here: up 1, down 2, left 4, right 8
JOINTS = {3: "│", 1: "│", 2: "│", 12: "─", 4: "─", 8: "─", 10: "╭", 9: "╰", 6: "╮", 5: "╯", 11: "├", 7: "┤", 14: "┬", 13: "┴", 15: "┼"}


@dataclass
class Flight:
    """A message on its way along the lines."""
    way: list[str]                  # the boxes it passes, from the sender on
    colour: str
    words: str                      # shown at the box it comes to
    wait: int = 0                   # frames until it leaves
    gone: float = 0.0               # cells

    PACE, REST = 2.5, 35            # cells in a frame; frames its words stay


class Picture:
    """The part of a tree that is on the screen."""

    def __init__(self) -> None:
        self.w = self.h = 0
        self.x = self.y = 0.0               # what is in the upper left corner
        self.to_x = self.to_y = 0
        self.boxes: dict[str, tuple[int, int, int, int]] = {}       # on the screen: x, y, width, height
        self.cells: list[list[str]] = []
        self.looks: list[list[Style]] = []
        self.flights: list[Flight] = []
        self.arrived: dict[str, tuple[str, str, int]] = {}         # box: words, colour, frames left

    # ---- messages

    def send(self, layout: Layout, a: str, b: str, colour: str, words: str, wait: int = 0) -> None:
        """Let a message go from one box to another, over the boxes between them."""
        nodes = layout.nodes
        if a not in nodes or b not in nodes or a == b:
            return
        up, down = [a], [b]
        while up[-1] not in down and (p := nodes[up[-1]].parent):
            up.append(p.id)
        while down[-1] not in up and (p := nodes[down[-1]].parent):
            down.append(p.id)
        if down[-1] in up:
            self.flights.append(Flight(up[:up.index(down[-1]) + 1] + down[-2::-1], colour, words, wait))

    def _fly(self, layout: Layout) -> None:
        for f in list(self.flights):
            if any(i not in layout.nodes for i in f.way):
                self.flights.remove(f)
                continue
            if f.wait > 0 or any(layout.nodes[i].grown < 1 for i in f.way):
                f.wait = max(0, f.wait - 1)
                continue
            path: list[tuple[int, int]] = []
            for a, b in zip(f.way, f.way[1:]):
                down = layout.nodes[b].parent is layout.nodes[a]
                cells = self._way(a if down else b, b if down else a)
                path += cells if down else cells[::-1]
            at = int(f.gone)
            for i, (x, y) in enumerate(path[max(0, at - 4):at + 1]):
                head = i == min(4, at)
                self.put(x, y, "◆" if head else "━" if self._is(x, y, "─━") else "┃" if self._is(x, y, "│┃") else "•", _style(_bright(f.colour), None, True))
            f.gone += Flight.PACE
            if f.gone >= len(path):
                self.flights.remove(f)
                self.arrived[f.way[-1]] = (f.words, f.colour, Flight.REST)

    def _is(self, x: int, y: int, what: str) -> bool:
        return 0 <= x < self.w and 0 <= y < self.h and self.cells[y][x] != "" and self.cells[y][x] in what

    def _way(self, parent: str, kid: str) -> list[tuple[int, int]]:
        """The cells of the line from a box to one that hangs on it."""
        (x, y, w, h), (kx, ky, _, kh) = self.boxes[parent], self.boxes[kid]
        start, mid, to, trunk = x + w, y + h // 2, ky + kh // 2, x + w + TRUNK
        ahead = 1 if to >= mid else -1
        return [(start + i, mid) for i in range(TRUNK)] + [(trunk, r) for r in range(mid, to + ahead, ahead)] + [(i, to) for i in range(trunk + 1, kx)]

    # ---- where to look

    def reveal(self, layout: Layout, chosen: str) -> None:
        """Turn to a box, with as much of its branch as there is room for."""
        n, room = layout.nodes[chosen], self.h - HEAD - 1
        last = max(k.level for k in n.kids) if n.kids else n.level
        first = n.parent.level if n.parent else n.level
        spans = [(layout.xs[a] - 1, layout.xs[b] + layout.widths[b] + 1) for a, b in ((first, last), (n.level, last), (n.level, n.level))]
        self.to_x = self._within(self.to_x, spans, self.w)
        self.to_y = self._within(self.to_y, [(n.top, n.top + n.tall), (n.y - 1, n.y + n.h + 1)], room)
        self.hold(layout)

    @staticmethod
    def _within(at: int, spans: list[tuple[int, int]], room: int) -> int:
        for low, high in spans:             # the last one matters most
            if high - low <= room:
                at = min(max(at, high - room), low)
        return at

    def hold(self, layout: Layout) -> None:
        self.to_x = max(0, min(self.to_x, layout.w - self.w))
        self.to_y = max(0, min(self.to_y, layout.h - (self.h - HEAD - 1)))

    def move(self, layout: Layout, dx: int, dy: int) -> None:
        self.to_x, self.to_y = self.to_x + dx, self.to_y + dy
        self.hold(layout)

    def step(self) -> bool:
        resting = bool(self.flights or self.arrived)
        self.arrived = {k: (words, colour, left - 1) for k, (words, colour, left) in self.arrived.items() if left > 1}
        return self._turn() or resting

    def _turn(self) -> bool:
        if (self.x, self.y) == (self.to_x, self.to_y):
            return False
        dx, dy = self.to_x - self.x, self.to_y - self.y
        self.x = self.to_x if abs(dx) < 1 else self.x + dx * 0.5
        self.y = self.to_y if abs(dy) < 1 else self.y + dy * 0.5
        return True

    def at(self, x: int, y: int) -> str | None:
        """The box under the mouse, or the one whose +3 it is."""
        if y < HEAD:
            return None
        return next((i for i, (bx, by, w, h) in self.boxes.items() if bx <= x < bx + w + (5 if y == by + h // 2 else 0) and by <= y < by + h), None)

    # ---- the drawing

    def put(self, x: int, y: int, text: str, look: Style, top: int = HEAD) -> None:
        """Write from a cell on; what is outside is left out, a wide character takes two cells."""
        if not top <= y < self.h:
            return
        cells, looks = self.cells[y], self.looks[y]
        for c in text:
            wide = cell_len(c)
            if not wide:
                continue
            if x >= 0 and x + wide <= self.w:
                cells[x], looks[x] = c, look
                if wide == 2:
                    cells[x + 1], looks[x + 1] = "", look
            x += wide

    def draw(self, layout: Layout, chosen: str | None = None, tick: int = 0) -> list[list[Segment]]:
        blank = _style(None)
        self.cells, self.looks = [[" "] * self.w for _ in range(self.h)], [[blank] * self.w for _ in range(self.h)]
        self.boxes = {}
        if layout.root and self.w:
            ox, oy = round(self.x), round(self.y) - HEAD - (1 if layout.h < self.h - HEAD else 0)
            for n in layout.nodes.values():
                y = self._stay(n, round(n.at), round(self.y))
                self.boxes[n.id] = (layout.xs[n.level] - ox, y - oy, layout.widths[n.level], n.h)
            self._rules(layout, ox)
            way: set[str] = set()           # from the root to the chosen box
            at = layout.nodes.get(chosen or "")
            while at:
                way.add(at.id)
                at = at.parent
            for n in layout.nodes.values():
                self._branch(n, way, tick)
            for n in layout.nodes.values():
                self._box(n, n.id == chosen, tick)
            self._fly(layout)
            self._titles(layout, ox)
        return [self._row(y) for y in range(self.h)]

    def _stay(self, n: Node, y: int, top: int) -> int:
        """A box whose branch is taller than the screen stays in sight while its branch is."""
        if not n.kids or n.tall <= n.h:
            return y
        room = self.h - HEAD - 1
        return max(n.top, min(max(min(y, top + room - n.h), top), n.top + n.tall - n.h))

    def _row(self, y: int) -> list[Segment]:
        out: list[Segment] = []
        text, look, cells, looks = "", None, self.cells[y], self.looks[y]
        for x in range(self.w):
            c = cells[x]
            if c == "" and (x == 0 or cell_len(cells[x - 1]) != 2) or len(c) and cell_len(c) == 2 and (x + 1 >= self.w or cells[x + 1] != ""):
                c = " "                     # half of a wide character that something else covers
            if looks[x] is not look:
                if text:
                    out.append(Segment(text, look))
                text, look = "", looks[x]
            text += c
        return [*out, Segment(text, look)]

    def _rules(self, layout: Layout, ox: int) -> None:
        for x, w in list(zip(layout.xs, layout.widths))[:-1]:
            for y in range(HEAD, self.h):
                self.put(x + w + RULE - ox, y, "┊", _style(LINE))

    def _titles(self, layout: Layout, ox: int) -> None:
        self.put(0, 1, "─" * self.w, _style(LINE), 0)
        for level, (x, w) in enumerate(zip(layout.xs, layout.widths)):
            here = [n for n in layout.nodes.values() if n.level == level]
            kind = here[0].kind if here else ""
            name = {"root": "Start", "swarm": "Swarms", "work": "Work"}.get(kind, "Agents" if level == 2 else "Next agents")
            self.put(x + 1 - ox, 0, clip(name, w - 5), _style(None, None, True), 0)
            if kind in ("swarm", "agent"):
                self.put(x + 2 - ox + cell_len(clip(name, w - 5)), 0, str(len(here)), _style(MUTED), 0)
            if level < len(layout.xs) - 1:
                self.put(x + w + RULE - ox, 1, "┬", _style(LINE), 0)
        if round(self.x) > 0:
            self.put(0, 0, "‹", _style(AMBER, None, True), 0)
        if round(self.x) + self.w < layout.w:
            self.put(self.w - 1, 0, "›", _style(AMBER, None, True), 0)

    def _branch(self, n: Node, way: set[str], tick: int) -> None:
        x, y, w, h = self.boxes[n.id]
        start, mid, trunk = x + w, y + h // 2, x + w + TRUNK
        if n.hidden and not n.kids and n.grown >= 1:
            self.put(start, mid, f"─ +{min(n.hidden, 99)}", _style(n.colour, None, True))
        kids = [k for k in n.kids if k.grown > 0]
        if not kids:
            return
        joints: dict[int, int] = {mid: 4}
        for k in kids:
            _, ky, _, kh = self.boxes[k.id]
            to = ky + kh // 2
            joints[to] = joints.get(to, 0) | 8
            for row in range(min(mid, to), max(mid, to) + 1):
                joints[row] = joints.get(row, 0) | (1 if row > min(mid, to) else 0) | (2 if row < max(mid, to) else 0)
        plain = _style(n.colour if n.kind == "agent" else LINE)      # an agent and its work have one colour
        self.put(start, mid, "─" * TRUNK, plain)
        for row, how in joints.items():
            self.put(trunk, row, JOINTS[how], plain)
        # each branch in its colour; one that works runs, and the way to the chosen box is bright and comes last
        for k in sorted(kids, key=lambda k: (k.id in way, k.busy)):
            kx, ky, _, kh = self.boxes[k.id]
            to, ahead = ky + kh // 2, 1 if ky + kh // 2 >= mid else -1
            path = [(start + i, mid) for i in range(TRUNK)] + [(trunk, r) for r in range(mid, to + ahead, ahead)] \
                + [(i, to) for i in range(trunk + 1, trunk + 1 + int((kx - trunk - 1) * min(1.0, k.grown * 2)))]
            for i, (px, py) in enumerate(path):
                shared = i < len(path) - (kx - trunk - 1)
                if k.lit:
                    look = _style(_bright(k.colour), None, True)
                elif k.busy:
                    look = _style(_bright(k.colour), None, True) if (i - tick) % 8 < 3 else _style(k.colour)
                elif k.id in way:
                    look = _style(None, None, True)
                elif shared:
                    continue
                else:
                    look = _style(k.colour)
                self.put(px, py, JOINTS[joints[py]] if px == trunk else "─", look)

    def _box(self, n: Node, mine: bool, tick: int) -> None:
        x, y, w, h = self.boxes[n.id]
        w = min(w, int(w * (n.grown * 2 - 1)))      # it unfolds to the right, after its line has come
        if w < 2 or y >= self.h or y + h <= HEAD:
            return
        edge = _style(_bright(n.colour) if mine or n.lit else n.colour, None, mine or n.lit > 0)
        bg = CHOSEN if mine else None
        tl, line, tr, side, bl, br, out, into = THICK if mine else THIN
        self.put(x, y, tl + line * (w - 2) + tr, edge)
        self.put(x, y + h - 1, bl + line * (w - 2) + br, edge)
        for i, r in enumerate(n.lines):
            row = y + 1 + i
            linked = row == y + h // 2 and n.grown >= 1
            self.put(x, row, into if linked and n.parent else side, edge)
            self.put(x + w - 1, row, out if linked and (n.kids or n.hidden) else side, edge)
            if w > 2:
                self.put(x + 1, row, " " * (w - 2), _style(None, bg))
            if n.grown >= 1:
                self._line(x + 2, row, w - 4, r, bg, SPINNER[tick % len(SPINNER)] if n.busy and not i and n.kind in ("swarm", "agent") else "")
        if n.grown >= 1:
            if n.above:
                self.put(x + 2, y, f" {clip(n.above, w - 6)} ", _style(None if n.kind == "work" else n.colour, None, n.kind == "work"))
            if n.hidden and n.kids:         # its line is taken by who went on from it
                self.put(x + 2, y + h - 1, f" +{n.hidden} ", _style(n.colour, None, True))
            if n.id in self.arrived:
                words, colour, _ = self.arrived[n.id]
                self.put(x + 2, y + h - 1, f" {clip('◆ ' + words, w - 6)} ", _style(_bright(colour), None, True))
            elif n.below:
                result = n.kind == "agent"
                words = f" {clip(('✓ ' if result else '') + n.below, w - 6)} "
                self.put(x + w - 2 - cell_len(words), y + h - 1, words, _style(TEAL if result else MUTED, None, result))

    def _line(self, x: int, y: int, room: int, r: Row, bg: str | None, spinner: str) -> None:
        right = clip(r.right, room // 2)
        left, end = room - (cell_len(right) + 1 if right else 0), x + room
        for i, (text, colour, bold) in enumerate(r.parts):
            text = f"{spinner} " if spinner and not i else clip(text, left)
            self.put(x, y, text, _style(colour or (ON_CHOSEN if bg else None), bg, bold))
            x, left = x + cell_len(text), left - cell_len(text)
        if right:
            tone = RED if right == "failed" else GREEN if right[:1] in "+−" else MUTED
            self.put(end - cell_len(right), y, right, _style(tone, bg))
