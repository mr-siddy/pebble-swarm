"""The graph in the terminal: boxes in four columns, from left to right.

Pebble Swarm, its swarms, each a box that is also its orchestrator, their agents, and what each agent did. Every column is as
wide as what is in it. A branch owns its rows, so no line of the tree ever crosses a box. Agents that have to do with each
other are joined by links, which run in a lane of their own right of the agents, and what they said is in their boxes. There is
no chance in it: the same swarms always give the same picture."""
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
LIT = 12                # frames
ITEMS = 3               # files or commands in one box
ROOT = "pebble-swarm"
GUTTER, TRUNK, RULE = 6, 1, 3       # between two columns: its width, and where the branch and the dotted line are
HEAD = 2                # rows of column titles
AGENTS, NEAR = 2, 2     # the level of the agents, and how far from their boxes the first link runs
SAID, SHINE = 2, 25     # messages in one box, the newest; frames that a new one shines
SAYS = 36               # how much room a column wants if something was said in it; that of the agents gives little of it away
WIDTHS = {"root": (16, 20), "swarm": (24, 40), "agent": (24, 40), "work": (24, 48)}     # the least and the most
GROUPS = {"read": "look", "search": "look", "edit": "edit", "run": "run", "other": "run", "test": "test"}


@dataclass
class Row:
    """One line in a box: pieces of text with their colour and whether they are bold, and one at the right end."""
    parts: list[tuple[str, str | None, bool]]
    right: str = ""
    loose: bool = False             # changes all the time, so the column does not follow its length
    of: str = ""                    # the message it shows


@dataclass
class Said:
    """What an agent said to another one, or heard from it, as its box shows it."""
    id: str
    arrow: str
    name: str                       # of the other one
    colour: str
    text: str


@dataclass
class Link:
    """Two agents that have to do with each other. `into`: the ends where something arrives, and the colour of who sent it."""
    a: str                          # the upper one
    b: str
    colour: str                     # of who began
    into: dict[str, str]
    track: int = 0                  # in the lane, the first one is next to the boxes
    rows: tuple[int, int] = (1, 1)  # where it leaves the boxes, from their top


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
    said: list[Said] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)     # in the box of a swarm: between its agents
    read: bool = False              # a swarm that was read in full
    busy: bool = False
    faint: bool = False             # an earlier agent, here only for what it says
    helper: bool = False            # a turn that is no agent's: it is not counted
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
    fresh: dict[str, int] = field(default_factory=dict)         # the same for each of its messages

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
        _swarm(root, s, world, details, opened)
    for n in root.all():
        n.level = n.parent.level + 1 if n.parent else 0
    return root


def _add(parent: Node, n: Node) -> Node:
    n.parent = parent
    parent.kids.append(n)
    return n


def _swarm(root: Node, s: dict, world: dict, details: dict[str, dict], opened: dict[str, bool]) -> None:
    d, busy, (mark, colour, words) = feed.whole(s, details), s["state"] != "closed", feed.doing(s)
    team, beside, old = feed.focus(s, details)
    boss = team.pop(0) if team and team[0]["role"] == "route" else None
    live = busy and d is not None
    about = Row([(feed.orchestrator(d) if live else words, colour, False)], feed.age(s, s.get("now") or world["now"]), loose=live)
    n = _add(root, Node(s["id"], "swarm", colour, [Row([(f"{mark} ", colour, True), (_one(feed.project(s)), None, True)]), about], swarm=s["id"],
                        agent=boss["id"] if boss else "", busy=busy, above="orchestrator" if boss or busy else "", read=d is not None))
    if not is_open(s, world, opened):
        n.hidden = len(team) + len(beside)
        return
    n.asked = _one(s["rounds"][-1]["text"]) if s.get("chat_id") else _one((d or {}).get("goal"))
    full = {a["id"]: a for a in feed.agents(d)} if d else {}
    if boss and boss["id"] in full and (used := _tokens(full[boss["id"]])):
        n.rows.append(used)
    n.below = _s(len(old), "earlier agent") if old else ""
    boxes, called = {}, {a["id"]: (_one(a["name"], 40), feed.tint(a["name"])) for a in s["agents"]}
    for brief in [*team, *beside]:
        a = full.get(brief["id"])
        box = boxes[brief["id"]] = _agent(s["id"], d, a, opened, brief["job_id"] == s["job_id"]) if d and a else _brief(s["id"], brief)
        box.helper = brief["role"] in feed.HELPERS
        if brief in beside:
            box.faint, box.below = True, "earlier agent"
        else:
            if (by := brief.get("built_on")) in called:
                box.above = f"{'checks' if d and a and feed.checks(d, a) else 'builds on'} {called[by][0]}"
            if len(parts := brief.get("joins") or []) > 1:
                box.above = "joins " + ", ".join(called[b["id"]][0] for b in s["agents"] if b["id"] in parts)
        _add(n, box)
    said = feed.talk(s, details, d)
    for i, box in [*boxes.items(), *([(boss["id"], n)] if boss else [])]:
        for m in [m for m in said if i in (m["from"], m["to"])][-SAID:]:
            name, tone = called.get(m["to"] if m["from"] == i else m["from"], ("Agent", MUTED))
            box.said.append(Said(m["id"], "→" if m["from"] == i else "←", name, tone, "handed over: " * (m["kind"] == "handover") + _one(m["text"])))
    n.links = _links(boxes, team, said, d, feed.since(s, details))


def _links(boxes: dict[str, Node], team: list[dict], said: list[dict], d: dict | None, jobs: list[str]) -> list[Link]:
    """Who has to do with whom in the newest round: whose changes or notes an agent got, and who said something to whom."""
    pairs = [(by, a["id"]) for a in team for by in dict.fromkeys([a.get("built_on"), *(a.get("joins") or [])])]
    pairs += [(by, m["to"]) for m in (d or {}).get("messages", []) if m["kind"] == "task" and m["id"].partition("/")[0] in jobs for by in m["of"]]
    pairs += [(m["from"], m["to"]) for m in said]
    out, order = {}, list(boxes)
    for a, b in pairs:
        if a in boxes and b in boxes and a != b:
            up, down = sorted((a, b), key=order.index)
            link = out.setdefault((up, down), Link(boxes[up].id, boxes[down].id, boxes[a].colour, {}))
            link.into[boxes[b].id] = boxes[a].colour
    return list(out.values())


def _tokens(a: dict) -> Row | None:
    v, running = a.get("vitals") or {}, feed.busy(a)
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
    colour, running, steps = feed.tint(a.get("name")), feed.busy(a), a.get("steps") or []
    words, tone = feed.verdict(d, a)
    words = words.removeprefix("its ")
    taken = now_in and bool(a["patch_digest"]) and a["patch_digest"] == feed.result_digest(d)
    who = [feed.program(d, a), _one(a["source"], 60), "planning" if a["role"] == "plan" else feed.HELPS["merge"][0] if a["role"] == "merge" else ""]
    now = Row([(_one(feed.step(steps[-1]).plain), MUTED, False)], loose=True) if a["state"] == "running" and a["role"] != "reply" and steps else Row([(words, tone, False)])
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
        self.links: list[Link] = []
        self.lane = 0                           # how wide the space for the links is, right of the agents
        self.w = self.h = 0

    def show(self, root: Node | None, room: int) -> None:
        """Take over a new tree. Boxes that were there move to their new place; new ones grow, the left ones first."""
        old, self.root = self.nodes, root
        self.nodes = {n.id: n for n in root.all()} if root else {}
        self.links = []
        if not root:
            return
        self._tracks([k for s in root.kids for k in s.links])
        self.measure(room)
        self._ports()
        self._place(root, 0)
        first = min((n.level for n in self.nodes.values() if n.id not in old), default=0)
        for n in self.nodes.values():
            was, home = old.get(n.id), old.get(n.swarm)
            if home and home.read and home.kids:        # else its swarm was just opened or read, and its messages are not news
                n.fresh = {m.id: was.fresh.get(m.id, 0) if was and any(m.id == x.id for x in was.said) else SHINE for m in n.said}
            if was:
                n.at, n.grown, n.lit = was.at, was.grown, was.lit
                if n.kind == "work" and n.rows != was.rows:
                    n.lit = LIT
            else:
                n.at, n.grown = n.y, -0.5 * (n.level - first)

    def _tracks(self, links: list[Link]) -> None:
        """Give each link a track in the lane, as few as there can be. Two may share one if one ends, at the latest, at the box
        where the other begins: a box has its links upwards above those downwards."""
        nth = {n.id: i for i, n in enumerate(n for n in self.nodes.values() if n.kind == "agent")}
        self.links = sorted(links, key=lambda k: (nth[k.a], nth[k.b]))
        tracks: list[list[Link]] = []
        for k in self.links:
            free = next((t for t in tracks if nth[t[-1].b] <= nth[k.a]), None)
            free.append(k) if free is not None else tracks.append([k])
        tracks.sort(key=lambda t: (sum(nth[k.b] - nth[k.a] for k in t) / len(t), nth[t[0].a], nth[t[0].b]))        # short ones next to the boxes
        apart = 2 if len(tracks) < 6 else 1
        for i, t in enumerate(tracks):
            for k in t:
                k.track = NEAR + i * apart
        self.lane = NEAR + apart * (len(tracks) - 1) + 2 if tracks else 0

    def _ports(self) -> None:
        """Each link leaves a box in a row of its own: those that go up above those that go down, and so that they do not cross
        each other. Never in the middle, where the line to its work is. If there are more links than rows, some share one."""
        for n in self.nodes.values():
            up = sorted((k for k in self.links if k.b == n.id), key=lambda k: k.track)
            down = sorted((k for k in self.links if k.a == n.id), key=lambda k: -k.track)
            rows = [r for r in range(1, n.h - 1) if r != n.h // 2]
            most = len(up) if len(up) + len(down) <= len(rows) else min(max(len(rows) * len(up) // (len(up) + len(down)), bool(up)), len(rows) - bool(down))
            above, below = rows[:most], rows[max(most, len(rows) - len(down)):]
            for i, k in enumerate(up):
                k.rows = k.rows[0], above[i * len(above) // len(up)]
            for i, k in enumerate(down):
                k.rows = below[i * len(below) // len(down)], k.rows[1]

    def right(self, n: Node) -> int:
        """Where the line to the kids of a box begins to branch, counted from the box."""
        return self.lane if n.kind == "agent" else 0

    def measure(self, room: int) -> None:
        """Each column gets the width of what is in it; if all do not fit, every one gives a part of what it can."""
        levels = 1 + max(n.level for n in self.nodes.values())
        least, want = [0] * levels, [0] * levels
        for n in self.nodes.values():
            low, high = WIDTHS[n.kind]
            need = max([28 if r.loose else sum(cell_len(p[0]) for p in r.parts) + (cell_len(r.right) + 2 if r.right else 0) for r in n.rows]
                       + [SAYS if n.kind == "agent" else 28] * bool(n.said) + [min(cell_len(n.asked), 34)] + [cell_len(t) + 2 for t in (n.above, n.below) if t]) + 4
            if n.said and n.kind == "agent":
                low = SAYS - 4
            least[n.level], want[n.level] = max(least[n.level], low), max(want[n.level], low, min(need + need % 2, high))
        spare, over = sum(want) - sum(least), sum(want) + GUTTER * (levels - 1) + self.lane + 2 - room
        if over > 0 and spare:
            want = [w - min(w - low, -(-(w - low) * over // spare)) for w, low in zip(want, least)]
        self.widths, self.xs = want, [1 + sum(want[:i]) + GUTTER * i + self.lane * (i > AGENTS) for i in range(levels)]
        self.w = self.xs[-1] + want[-1] + 1 + self.lane * (levels == AGENTS + 1)
        for n in self.nodes.values():
            n.lines = list(n.rows)
            if n.asked:
                lines = wrap(n.asked, want[n.level] - 6, 3)
                n.lines[1:1] = [Row([(f"{PROMPT} " if not i else "  ", MUTED, False), (t, None, False)]) for i, t in enumerate(lines)]
            for m in n.said:
                head = f"{m.arrow} {m.name} "
                first, *more = wrap(f"{'x' * cell_len(head)} {m.text}", want[n.level] - 4, 2)
                n.lines.append(Row([(head, m.colour, True), (first[cell_len(head):], None, False)], of=m.id))
                n.lines += [Row([(f"  {t}", None, False)], of=m.id) for t in more]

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
            if any(n.fresh.values()):
                n.fresh, moving = {i: max(0, left - 1) for i, left in n.fresh.items()}, True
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
    """A message on its way along the lines, or along the link of two agents."""
    way: list[str]                  # the boxes it passes, from the sender on
    colour: str
    words: str                      # shown at the box it comes to, if they are not in it anyway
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
        """Let a message go from one box to another: along their link, else over the boxes between them."""
        nodes = layout.nodes
        if a not in nodes or b not in nodes or a == b:
            return
        if any({a, b} == {k.a, k.b} for k in layout.links):
            self.flights.append(Flight([a, b], colour, words, wait))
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
            linked = next((k for k in layout.links if {k.a, k.b} == set(f.way)), None)
            if any(i not in layout.nodes for i in f.way) or not linked and any(
                    layout.nodes[a].parent is not layout.nodes[b] and layout.nodes[b].parent is not layout.nodes[a] for a, b in zip(f.way, f.way[1:])):
                self.flights.remove(f)
                continue
            if f.wait > 0 or any(layout.nodes[i].grown < 1 for i in f.way):
                f.wait = max(0, f.wait - 1)
                continue
            path: list[tuple[int, int]] = []
            for a, b in zip(f.way, f.way[1:]):
                down = layout.nodes[b].parent is layout.nodes[a] if not linked else a == linked.a
                cells = self.course(linked) if linked else self._way(layout, a if down else b, b if down else a)
                path += cells if down else cells[::-1]
            at = int(f.gone)
            for i, (x, y) in enumerate(path[max(0, at - 4):at + 1]):
                head = i == min(4, at)
                self.put(x, y, "◆" if head else "━" if self._is(x, y, "─━") else "┃" if self._is(x, y, "│┃") else "•", _style(_bright(f.colour), None, True))
            f.gone += Flight.PACE
            if f.gone >= len(path):
                self.flights.remove(f)
                if f.words:
                    self.arrived[f.way[-1]] = (f.words, f.colour, Flight.REST)

    def _is(self, x: int, y: int, what: str) -> bool:
        return 0 <= x < self.w and 0 <= y < self.h and self.cells[y][x] != "" and self.cells[y][x] in what

    def course(self, k: Link) -> list[tuple[int, int]]:
        """The cells of a link, from its upper box through its track to the lower one."""
        (x, y, w, _), (_, by, _, _) = self.boxes[k.a], self.boxes[k.b]
        start, top, end = x + w, y + k.rows[0], by + k.rows[1]
        ahead = 1 if end >= top else -1
        return [(start + i, top) for i in range(k.track)] + [(start + k.track, r) for r in range(top, end + ahead, ahead)] + [(start + i, end) for i in reversed(range(k.track))]

    def _way(self, layout: Layout, parent: str, kid: str) -> list[tuple[int, int]]:
        """The cells of the line from a box to one that hangs on it."""
        (x, y, w, h), (kx, ky, _, kh) = self.boxes[parent], self.boxes[kid]
        start, mid, to = x + w, y + h // 2, ky + kh // 2
        trunk = start + layout.right(layout.nodes[parent]) + TRUNK
        ahead = 1 if to >= mid else -1
        return [(i, mid) for i in range(start, trunk)] + [(trunk, r) for r in range(mid, to + ahead, ahead)] + [(i, to) for i in range(trunk + 1, kx)]

    # ---- where to look

    def reveal(self, layout: Layout, chosen: str) -> None:
        """Turn to a box, with as much of its branch as there is room for."""
        n, room = layout.nodes[chosen], self.h - HEAD - 1
        last = max(k.level for k in n.kids) if n.kids else n.level
        first = n.parent.level if n.parent else n.level
        spans = [(layout.xs[a] - 1, layout.xs[b] + layout.widths[b] + 1 + layout.lane * (b == AGENTS)) for a, b in ((first, last), (n.level, last), (n.level, n.level))]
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

    def at(self, x: int, y: int, layout: Layout) -> str | None:
        """The box under the mouse, or the one whose +3 it is."""
        if y < HEAD:
            return None
        return next((i for i, (bx, by, w, h) in self.boxes.items() if bx <= x < bx + w + (5 + layout.right(layout.nodes[i]) if y == by + h // 2 else 0) and by <= y < by + h), None)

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
                self._branch(layout, n, way, tick)
            self._links(layout, chosen)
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
        for level, (x, w) in enumerate(list(zip(layout.xs, layout.widths))[:-1]):
            for y in range(HEAD, self.h):
                self.put(x + w + RULE + layout.lane * (level == AGENTS) - ox, y, "┊", _style(LINE))

    def _titles(self, layout: Layout, ox: int) -> None:
        self.put(0, 1, "─" * self.w, _style(LINE), 0)
        for level, (x, w) in enumerate(zip(layout.xs, layout.widths)):
            here = [n for n in layout.nodes.values() if n.level == level]
            kind = here[0].kind if here else ""
            name = {"root": "Start", "swarm": "Swarms", "agent": "Agents", "work": "Work"}.get(kind, "")
            self.put(x + 1 - ox, 0, clip(name, w - 5), _style(None, None, True), 0)
            if kind in ("swarm", "agent"):
                self.put(x + 2 - ox + cell_len(clip(name, w - 5)), 0, str(sum(not n.helper for n in here)), _style(MUTED), 0)
            if level < len(layout.xs) - 1:
                self.put(x + w + RULE + layout.lane * (level == AGENTS) - ox, 1, "┬", _style(LINE), 0)
        if round(self.x) > 0:
            self.put(0, 0, "‹", _style(AMBER, None, True), 0)
        if round(self.x) + self.w < layout.w:
            self.put(self.w - 1, 0, "›", _style(AMBER, None, True), 0)

    def _links(self, layout: Layout, chosen: str | None) -> None:
        """The links in their lane. What goes up or down there is never broken: a line that comes from the side goes on behind it.
        Those of the chosen box are bright and come last."""
        links = sorted((k for k in layout.links if layout.nodes[k.a].grown >= 1 and layout.nodes[k.b].grown >= 1), key=lambda k: chosen in (k.a, k.b))
        ways, joints = [self.course(k) for k in links], {}
        looks = [_style(_bright(k.colour), None, True) if chosen in (k.a, k.b) else _style(k.colour) for k in links]
        for k, way in zip(links, ways):
            up = way[k.track:-k.track]
            rows = sorted((up[0][1], up[-1][1]))
            for c in up:
                joints[c] = joints.get(c, 0) | (c[1] > rows[0]) | 2 * (c[1] < rows[1]) | 4 * (c[1] in rows)
        for k, way in zip(links, ways):         # one that leaves a box in the same row as another one goes on from its corner
            for c in way[:k.track] + way[-k.track:]:
                if joints.get(c, 3) != 3:
                    joints[c] |= 12
        for k, way, look in zip(links, ways, looks):
            for x, y in way[:k.track] + way[-k.track:]:
                self.put(x, y, "─", look)
        for k, way, look in zip(links, ways, looks):
            for x, y in way[k.track:-k.track]:
                self.put(x, y, JOINTS[joints[x, y]], look)
        for k, way in zip(links, ways):
            for end, (x, y) in ((k.a, way[0]), (k.b, way[-1])):
                if end in k.into:
                    self.put(x, y, "◀", _style(k.into[end], None, True))

    def _branch(self, layout: Layout, n: Node, way: set[str], tick: int) -> None:
        x, y, w, h = self.boxes[n.id]
        start, mid = x + w, y + h // 2
        over = layout.right(n) + TRUNK          # through the lane of the links
        trunk = start + over
        if n.hidden and not n.kids and n.grown >= 1:
            self.put(start, mid, f"{'─' * over} +{min(n.hidden, 99)}", _style(n.colour, None, True))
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
        self.put(start, mid, "─" * over, plain)
        for row, how in joints.items():
            self.put(trunk, row, JOINTS[how], plain)
        # each branch in its colour; one that works runs, and the way to the chosen box is bright and comes last
        for k in sorted(kids, key=lambda k: (k.id in way, k.busy)):
            kx, ky, _, kh = self.boxes[k.id]
            to, ahead = ky + kh // 2, 1 if ky + kh // 2 >= mid else -1
            path = [(i, mid) for i in range(start, trunk)] + [(trunk, r) for r in range(mid, to + ahead, ahead)] \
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
                    look = _style(LINE if k.faint else k.colour)
                self.put(px, py, JOINTS[joints[py]] if px == trunk else "─", look)

    def _box(self, n: Node, mine: bool, tick: int) -> None:
        x, y, w, h = self.boxes[n.id]
        w = min(w, int(w * (n.grown * 2 - 1)))      # it unfolds to the right, after its line has come
        if w < 2 or y >= self.h or y + h <= HEAD:
            return
        edge = _style(_bright(n.colour) if mine or n.lit else LINE if n.faint else n.colour, None, mine or n.lit > 0)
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
                if n.fresh.get(r.of):
                    r = Row([(t, _bright(c or n.colour), True) for t, c, _ in r.parts])
                elif n.faint:
                    r = Row([(t, MUTED if c is None or i and not r.of else c, False) for t, c, _ in r.parts], r.right)
                self._line(x + 2, row, w - 4, r, bg, SPINNER[tick % len(SPINNER)] if n.busy and not i and n.kind in ("swarm", "agent") else "")
        if n.grown >= 1:
            if n.above:
                self.put(x + 2, y, f" {clip(n.above, w - 6)} ", _style(None if n.kind == "work" else n.colour, None, n.kind == "work"))
            if n.id in self.arrived:
                words, colour, _ = self.arrived[n.id]
                self.put(x + 2, y + h - 1, f" {clip('◆ ' + words, w - 6)} ", _style(_bright(colour), None, True))
            elif n.below:
                result = n.kind == "agent" and not n.faint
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
