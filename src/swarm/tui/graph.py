"""The graph in the terminal: where the nodes are, and how they become characters.

Nodes find their own places. Each one keeps its position relative to its parent (a swarm's agents, an agent's
files), so only the children of one parent push each other away. One unit is one pixel, half a character high;
links are finer, in braille dots. There is no chance in it: the same swarms always settle the same way."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable

from rich.segment import Segment
from rich.style import Style

from swarm.tui import feed
from swarm.tui.logo import BAYER, shade
from swarm.tui.theme import GREEN, LINE, MUTED, RED, agent_colour

GAP, GOLDEN = 2.0, math.pi * (3 - math.sqrt(5))
SHOWN = 40              # swarms in the graph of all swarms, the newest
DOTS = 40               # files and commands of one agent
MAX_SCALE = 1.7


@dataclass
class Node:
    id: str
    kind: str                       # swarm, agent or step
    r: float
    colour: str
    label: str = ""
    parent: str | None = None
    busy: bool = False
    hollow: bool = False
    x: float = 0.0                  # from its parent, or from the middle
    y: float = 0.0
    grown: float = 0.0
    reach: float = 0.0              # how far it and its children extend
    kids: list["Node"] = field(default_factory=list)


@dataclass(frozen=True)
class Link:
    a: str
    b: str
    kind: str                       # part (of its parent), built (on its patch) or talk (same conversation)
    busy: bool = False


# ---------------------------------------------------------------- what the graph shows


def of_world(world: dict) -> tuple[list[Node], list[Link]]:
    """The newest swarms with their agents."""
    nodes, links, last = [], [], {}
    for s in world["swarms"][-SHOWN:]:
        mark, colour, _ = feed.standing(s)
        jid, busy = s["job_id"], s["state"] != "closed"
        nodes.append(Node(jid, "swarm", 3.4, colour, f"{mark} {feed.title(s['name'], 24)}", busy=busy))
        if s.get("chat_id"):
            if s["chat_id"] in last:
                links.append(Link(last[s["chat_id"]], jid, "talk"))
            last[s["chat_id"]] = jid
        for i, a in enumerate(s["agents"]):
            running = a["state"] == "running"
            nodes.append(Node(a["id"], "agent", 1.5, agent_colour(i), feed.clean(a["name"], 24), jid, running, a["state"] == "lost"))
            links.append(Link(jid, a["id"], "part", running))
            if a.get("built_on"):
                links.append(Link(a["built_on"], a["id"], "built"))
    return nodes, links


def of_swarm(job: str, d: dict) -> tuple[list[Node], list[Link]]:
    """One swarm: its agents, and a dot for each file and command of theirs, however often they came back to it."""
    mark, colour, _ = feed.standing(d)
    nodes, links = [Node(job, "swarm", 3.6, colour, f"{mark} {feed.title(d.get('name'), 30)}", busy=d.get("state") != "closed")], []
    for i, a in enumerate(feed.agents(d)):
        running, mine = a["state"] == "running", agent_colour(i)
        nodes.append(Node(a["id"], "agent", 2.8, mine, feed.clean(a.get("name"), 24), job, running, a["state"] == "lost"))
        links.append(Link(job, a["id"], "part", running))
        if by := feed.built_on(d, a):
            links.append(Link(by["id"], a["id"], "built"))
        newest: dict[tuple[str, str], dict] = {}
        for s in a.get("steps") or []:
            if s["kind"] != "say":
                newest[s["kind"], s["text"]] = s
        for s in list(newest.values())[-DOTS:]:
            tone = {"edit": mine, "test": MUTED if s["ok"] is None else GREEN if s["ok"] else RED}.get(s["kind"], MUTED)
            at = f"{a['id']}/{s['kind']}/{s['text']}"
            nodes.append(Node(at, "step", 1.3 if s["kind"] in ("edit", "test") else 0.8, tone, _short(s), a["id"], s["ok"] is None and running, s["ok"] is False))
            links.append(Link(a["id"], at, "part"))
    return nodes, links


def _short(s: dict) -> str:
    text = feed.clean(s["text"], 200).replace("\n", " ")
    text = text.rsplit("/", 1)[-1] if s["kind"] in ("read", "edit") else text
    return text if len(text) <= 22 else text[:21] + "…"


# ---------------------------------------------------------------- where the nodes are


class Layout:
    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {}
        self.links: list[Link] = []
        self.roots: list[Node] = []
        self.wide = 2.0             # width of the picture for each unit of height

    def settle(self, steps: int) -> None:
        for _ in range(steps):
            self.step()

    def show(self, nodes: Iterable[Node], links: list[Link]) -> None:
        """Take over what changed. Nodes that were there stay where they are; new ones start at their parent."""
        old, self.nodes, self.links = self.nodes, {n.id: n for n in nodes}, links
        self.roots = []
        for n in self.nodes.values():
            family = self.nodes[n.parent].kids if n.parent else self.roots
            if was := old.get(n.id):
                n.x, n.y, n.grown, n.reach = was.x, was.y, was.grown, was.reach
            else:
                turn, out = len(family) * GOLDEN, n.r if n.parent else 11 * math.sqrt(len(family))
                n.x, n.y, n.reach = math.cos(turn) * out, math.sin(turn) * out, n.r
            family.append(n)

    def step(self) -> float:
        """Move everything a little; returns how far the fastest node went."""
        pulls: dict[str | None, list[tuple[Node, Node]]] = {}
        for k in self.links:
            a, b = self.nodes.get(k.a), self.nodes.get(k.b)
            if k.kind != "part" and a and b and a.parent == b.parent:
                pulls.setdefault(a.parent, []).append((a, b))
        fastest = self._family(None, self.roots, pulls.get(None, []))
        for n in reversed(self.nodes.values()):         # children before their parents
            if n.kids:
                fastest = max(fastest, self._family(n, n.kids, pulls.get(n.id, [])))
            n.reach = max([n.r] + [math.hypot(c.x, c.y) + c.reach for c in n.kids])
            if n.grown < 1:
                n.grown, fastest = min(1.0, n.grown + 0.12), 1.0
        return fastest

    def _family(self, parent: Node | None, kids: list[Node], pulls: list[tuple[Node, Node]]) -> float:
        move = [[0.0, 0.0] for _ in kids]
        at = {n.id: i for i, n in enumerate(kids)}
        for i, a in enumerate(kids):
            if parent is None:
                move[i][0] -= a.x * 0.03 / self.wide
                move[i][1] -= a.y * 0.03 * self.wide
            else:
                d = math.hypot(a.x, a.y) or 1e-6
                by = (parent.r + a.reach + GAP * (1.5 if a.kind == "step" else 2.2) - d) * (0.35 if d < parent.r + a.r + 1 else 0.08) / d
                move[i][0] += a.x * by
                move[i][1] += a.y * by
            for j in range(i):
                b = kids[j]
                dx, dy = a.x - b.x, a.y - b.y
                d, want = math.hypot(dx, dy) or 1e-6, a.reach + b.reach + (GAP if a.kind != "step" else 1.0)
                push = (want - d) * 0.25 if d < want else 0.0
                if a.kind == "agent":               # agents spread around their swarm, too
                    push += 0.8 / d
                if push:
                    move[i][0] += dx / d * push
                    move[i][1] += dy / d * push
                    move[j][0] -= dx / d * push
                    move[j][1] -= dy / d * push
        for a, b in pulls:
            dx, dy = b.x - a.x, b.y - a.y
            d = math.hypot(dx, dy) or 1e-6
            pull = max(0.0, d - a.reach - b.reach - 2 * GAP) * 0.03 / d
            for n, sign in ((a, 1), (b, -1)):
                move[at[n.id]][0] += dx * pull * sign
                move[at[n.id]][1] += dy * pull * sign
        fastest = 0.0
        for n, (mx, my) in zip(kids, move):
            far = math.hypot(mx, my)
            slow = min(1.0, 2.5 / far) if far else 0.0
            n.x, n.y, fastest = n.x + mx * slow, n.y + my * slow, max(fastest, far * slow)
        return fastest

    def place(self, n: Node) -> tuple[float, float]:
        x, y = n.x, n.y
        while n.parent:
            n = self.nodes[n.parent]
            x, y = x + n.x, y + n.y
        return x, y

    def places(self) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        for n in self.nodes.values():               # parents come before their children
            px, py = out[n.parent] if n.parent else (0.0, 0.0)
            out[n.id] = px + n.x, py + n.y
        return out

    def towards(self, chosen: str, dx: int, dy: int) -> str:
        """The next node in a direction, for the arrow keys."""
        at = self.places()
        x, y = at[chosen]
        best, far = chosen, math.inf
        for i, (nx, ny) in at.items():
            along, aside = (nx - x) * dx + (ny - y) * dy, abs((nx - x) * dy) + abs((ny - y) * dx)
            if i != chosen and along > 0.5 and aside <= along * 1.5 and (cost := along + 2 * aside) < far:
                best, far = i, cost
        return best


# ---------------------------------------------------------------- how it is drawn


@lru_cache(4096)
def _style(fg: str | None, bg: str | None = None, bold: bool = False, reverse: bool = False) -> Style:
    return Style(color=fg, bgcolor=bg, bold=bold or None, reverse=reverse or None)


@lru_cache(4096)
def _shaded(colour: str, by: float) -> str:
    return shade(colour, by)


BRAILLE = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))


class Picture:
    """The part of a layout that is on the screen."""

    def __init__(self) -> None:
        self.w = self.h = 0
        self.x = self.y = 0.0       # what is in the middle
        self.scale = 0.0            # 0: not looked at anything yet
        self.zoom = 1.0

    def look(self, layout: Layout, chosen: str | None) -> float:
        """Turn towards everything, or the chosen node when zoomed in; returns how far it still is."""
        at = layout.places()
        if not at or not self.w:
            return 0.0
        box = [(x - n.r, x + n.r, y - n.r, y + n.r) for n in layout.nodes.values() for x, y in [at[n.id]]]
        left, right, top, down = min(b[0] for b in box), max(b[1] for b in box), min(b[2] for b in box), max(b[3] for b in box)
        fit = min((self.w - 12) / (right - left + 1), (self.h * 2 - 8) / (down - top + 1), MAX_SCALE)
        scale, x, y = max(fit, 0.02) * self.zoom, (left + right) / 2, (top + down) / 2
        if self.zoom > 1 and chosen in at:
            x, y = at[chosen]
        if not self.scale:
            self.scale, self.x, self.y = scale, x, y
        off = max(abs(x - self.x) * scale, abs(y - self.y) * scale, abs(scale / self.scale - 1) * 40)
        self.x, self.y, self.scale = self.x + (x - self.x) * 0.25, self.y + (y - self.y) * 0.25, self.scale + (scale - self.scale) * 0.25
        return off

    def on_screen(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.x) * self.scale + self.w / 2, (y - self.y) * self.scale + self.h

    def at(self, layout: Layout, col: int, row: int) -> str | None:
        """The node under the mouse."""
        best, near = None, 2.5
        for i, (x, y) in layout.places().items():
            sx, sy = self.on_screen(x, y)
            d = math.hypot(sx - col - 0.5, sy - row * 2 - 1) - layout.nodes[i].r * self.scale
            if d < near:
                best, near = i, d
        return best

    def draw(self, layout: Layout, chosen: str | None = None, tick: int = 0) -> list[list[Segment]]:
        w, h = self.w, self.h
        pixels: list[list[str | None]] = [[None] * w for _ in range(h * 2)]
        dots = [[0] * w for _ in range(h)]
        inks: list[list[str]] = [[LINE] * w for _ in range(h)]
        spots = {i: self.on_screen(x, y) for i, (x, y) in layout.places().items()}
        for k in layout.links:
            if k.a in spots and k.b in spots:
                self._line(dots, inks, spots, layout, k, tick)
        for n in layout.nodes.values():
            self._pebble(pixels, *spots[n.id], n, tick)
        words = self._labels(layout, spots, pixels, chosen)

        rows = []
        for y in range(h):
            row: list[Segment] = []
            up, down = pixels[2 * y], pixels[2 * y + 1]
            text, style = "", None
            for x in range(w):
                a, b = up[x], down[x]
                if (y, x) in words:
                    char, look = words[y, x]
                elif a and b:
                    char, look = "▀", _style(a, b)
                elif a or b:
                    char, look = ("▀" if a else "▄"), _style(a or b)
                elif dots[y][x]:
                    char, look = chr(0x2800 + dots[y][x]), _style(inks[y][x])
                else:
                    char, look = " ", _style(None)
                if look is not style:
                    if text:
                        row.append(Segment(text, style))
                    text, style = "", look
                text += char
            row.append(Segment(text, style))
            rows.append(row)
        return rows

    def _line(self, dots, inks, spots, layout: Layout, k: Link, tick: int) -> None:
        (x1, y1), (x2, y2) = spots[k.a], spots[k.b]
        a, b = layout.nodes[k.a], layout.nodes[k.b]
        long = math.hypot(x2 - x1, y2 - y1)
        start, end = a.r * self.scale, long * min(a.grown, b.grown) - b.r * self.scale
        colour = b.colour if k.kind == "built" or k.busy else LINE
        for i in range(int(start * 2), int(end * 2) + 1):
            if (k.busy and (i - tick) % 6 > 2) or (k.kind == "talk" and i % 4 > 1):     # a busy link runs, a conversation is dashed
                continue
            t = i / 2 / long if long else 0
            dx, dy = int((x1 + (x2 - x1) * t) * 2), int((y1 + (y2 - y1) * t) * 2)
            col, row = dx // 2, dy // 4
            if 0 <= col < self.w and 0 <= row < self.h:
                dots[row][col] |= BRAILLE[dy % 4][dx % 2]
                if colour != LINE:
                    inks[row][col] = colour

    def _pebble(self, pixels, sx: float, sy: float, n: Node, tick: int) -> None:
        r = max(n.r * self.scale * n.grown, 0.5)
        halo = r + (1.6 + math.sin(tick / 4) * 0.8 if n.busy and n.kind != "step" else 0)
        if r < 1:
            x, y = int(sx), int(sy)
            if 0 <= x < self.w and 0 <= y < self.h * 2:
                pixels[y][x] = n.colour
            return
        for y in range(max(0, int(sy - halo)), min(self.h * 2, int(sy + halo) + 2)):
            for x in range(max(0, int(sx - halo)), min(self.w, int(sx + halo) + 2)):
                dx, dy = x + 0.5 - sx, y + 0.5 - sy
                d, level = math.hypot(dx, dy), (BAYER[y % 4][x % 4] + 0.5) / 16
                if d <= r:
                    if n.hollow and d < r - 1.1:
                        continue
                    light = 0.55 - (dx + dy) / r * 0.42
                    pixels[y][x] = _shaded(n.colour, 0.38 if light > 0.45 + level * 0.6 else -0.28 if light < level * 0.45 else 0)
                elif d <= halo and (level + tick / 16) % 1 < 0.35:      # grains around one that works
                    pixels[y][x] = n.colour

    def _labels(self, layout: Layout, spots, pixels, chosen: str | None) -> dict[tuple[int, int], tuple[str, Style]]:
        out: dict[tuple[int, int], tuple[str, Style]] = {}
        order = {"swarm": 1, "agent": 2, "step": 3}
        family = {chosen, layout.nodes[chosen].parent} if chosen in layout.nodes else set()
        for n in sorted(layout.nodes.values(), key=lambda n: 0 if n.id == chosen else order[n.kind]):
            mine = n.id == chosen
            if not n.label or (n.kind == "step" and not mine and n.parent not in family):
                continue
            sx, sy = spots[n.id]
            r, text = n.r * self.scale, f" {n.label} " if mine else n.label
            left, under, over = int(sx - len(text) / 2 + 0.5), int((sy + r) / 2) + 1, int((sy - r) / 2) - 1
            aside = len(text) // 2
            spots_for = [(row, left + by) for by in (0, -aside, aside) for row in (under, over, under + 1, over - 1)][:12 if n.kind != "step" else 2]
            free = next(((row, at) for row, at in spots_for if 0 <= row < self.h and 0 <= at <= self.w - len(text)
                         and not any((row, at + i) in out for i in range(-1, len(text) + 1))
                         and not any(pixels[row * 2 + p][at + i] for p in (0, 1) for i in range(len(text)))), None)
            if free is None and (mine or n.kind == "swarm" or (n.kind == "agent" and r > 3)) and len(text) <= self.w:      # always named
                free = min(max(under, 0), self.h - 1), min(max(left, 0), self.w - len(text))
            if free:
                row, left = free
                look = _style(None, None, True, True) if mine else _style(None, None, True) if n.kind == "swarm" else _style(n.colour if n.kind == "agent" else MUTED)
                out |= {(row, left + i): (c, look) for i, c in enumerate(text)}
        return out
