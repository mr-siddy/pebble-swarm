"""The logo as pixels: three balanced pebbles whose right side breaks up into single grains, the swarm.

Two pixels fit in one character (▀ and ▄). Shade and break-up both come from an ordered (Bayer) dither, so
the picture is the same every time."""
from __future__ import annotations

from rich.color import Color
from rich.style import Style
from rich.text import Text

from swarm.tui.theme import GREEN, SAND, TEAL

BAYER = ((0, 8, 2, 10), (12, 4, 14, 6), (3, 11, 1, 9), (15, 7, 13, 5))
WIDTH, HEIGHT = 25, 12
# colour, first row, and for each row of the pebble its first and last pixel
PEBBLES = ((GREEN, 0, ((4, 16), (3, 17), (5, 15))), (SAND, 4, ((2, 18), (1, 19), (3, 17))),
           (TEAL, 8, ((1, 20), (0, 21), (0, 21), (2, 19))))
BREAKS = 0.55           # where along a pebble the grains begin
GRAINS = 4              # how far they fly past its end


def shade(colour: str, by: float) -> str:
    r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    to = 255 if by > 0 else 0
    return "#" + "".join(f"{round(c + (to - c) * abs(by)):02x}" for c in (r, g, b))


def pixels() -> list[list[str | None]]:
    grid: list[list[str | None]] = [[None] * WIDTH for _ in range(HEIGHT)]
    for colour, top, rows in PEBBLES:
        for dy, (left, right) in enumerate(rows):
            y = top + dy
            for x in range(left, min(right + GRAINS, WIDTH - 1) + 1):
                level = (BAYER[y % 4][x % 4] + 0.5) / 16
                along = (x - left) / (right - left)
                if along > BREAKS and level < (along - BREAKS) / (1.25 - BREAKS):
                    continue
                light = 1.15 - along - dy / len(rows) * 0.6
                grid[y][x] = shade(colour, 0.38 if light > 0.45 + level * 0.6 else -0.28 if light < level * 0.45 else 0)
    return grid


def render() -> Text:
    grid, out = pixels(), Text(no_wrap=True)
    for y in range(0, HEIGHT, 2):
        for up, down in zip(grid[y], grid[y + 1]):
            if up and down:
                out.append("▀", Style(color=Color.parse(up), bgcolor=Color.parse(down)))
            elif up or down:
                out.append("▀" if up else "▄", Style(color=Color.parse(up or down)))
            else:
                out.append(" ")
        if y + 2 < HEIGHT:
            out.append("\n")
    return out
