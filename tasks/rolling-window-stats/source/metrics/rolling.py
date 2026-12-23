"""Rolling-window statistics over integer time series. See README.md."""
from __future__ import annotations

from pathlib import Path
from typing import NamedTuple, Sequence


class Window(NamedTuple):
    end: int      # index of the last value in the window
    total: int
    peak: int
    low: int


def load_series(path: str | Path) -> list[int]:
    """One integer per line; blank lines are ignored."""
    return [int(line) for line in Path(path).read_text().split() if line]


def rolling(values: Sequence[int], window: int) -> list[Window]:
    if window < 1:
        raise ValueError("window must be >= 1")
    out = []
    for end in range(window - 1, len(values)):
        chunk = values[end - window + 1:end + 1]
        out.append(Window(end, sum(chunk), max(chunk), min(chunk)))
    return out


def report(values: Sequence[int], windows: Sequence[int]) -> dict[int, list[Window]]:
    return {w: rolling(values, w) for w in windows}
