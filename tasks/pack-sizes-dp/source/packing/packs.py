"""Minimum number of fixed-size packs that make up an exact quantity. See README.md."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


@dataclass(frozen=True)
class OrderLine:
    sku: str
    quantity: int
    pack_sizes: tuple[int, ...]


def load_orders(path: str | Path) -> list[OrderLine]:
    with open(path, newline="", encoding="utf-8") as f:
        return [OrderLine(row["sku"], int(row["quantity"]), tuple(int(s) for s in row["pack_sizes"].split()))
                for row in csv.DictReader(f)]


def min_packs(quantity: int, pack_sizes: Sequence[int]) -> int | None:
    """Fewest packs summing to exactly `quantity`, or None if impossible."""
    if quantity < 0:
        raise ValueError("quantity must be >= 0")
    if not pack_sizes or any(s <= 0 for s in pack_sizes):
        raise ValueError("pack sizes must be positive")
    return _fewest(quantity, tuple(pack_sizes))


def _fewest(quantity: int, sizes: tuple[int, ...]) -> int | None:
    if quantity == 0:
        return 0
    best = None
    for size in sizes:
        if size <= quantity:
            rest = _fewest(quantity - size, sizes)
            if rest is not None and (best is None or rest + 1 < best):
                best = rest + 1
    return best


def plan_orders(lines: Iterable[OrderLine]) -> list[tuple[str, int | None]]:
    return [(line.sku, min_packs(line.quantity, line.pack_sizes)) for line in lines]
