"""Regenerate this task's order files (not part of the task digest; kept for provenance).

    python gen_corpus.py   # writes source/bench_data/orders.csv (public) and hidden/orders.csv

The naive search is exponential, so lines are drawn at random and kept while the total number
of recursive calls the naive search makes stays within a budget (deterministic, machine-free).
"""
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent


class _TooMany(Exception):
    pass


def naive_calls(quantity: int, sizes: tuple[int, ...], limit: int) -> int:
    """Recursive calls the naive search makes (raises _TooMany past `limit`)."""
    calls = 0

    def go(q: int) -> None:
        nonlocal calls
        calls += 1
        if calls > limit:
            raise _TooMany
        for s in sizes:
            if s <= q:
                go(q - s)

    go(quantity)
    return calls


def generate(seed: int, budget: int) -> list[tuple[str, int, tuple[int, ...]]]:
    """Random lines until the naive search's total call count reaches ~budget."""
    rng = random.Random(seed)
    out, spent = [], 0
    while spent < budget * 0.95:
        sizes = tuple(sorted(rng.sample(range(2, 26), rng.randint(2, 4))))
        quantity = rng.randint(10, 90)
        try:
            calls = naive_calls(quantity, sizes, min(budget // 10, budget - spent))
        except _TooMany:
            continue
        spent += calls
        out.append((f"SKU-{seed}{len(out):04d}", quantity, sizes))
    return out


def write(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("sku,quantity,pack_sizes\n"
                    + "".join(f"{sku},{q},{' '.join(map(str, sizes))}\n" for sku, q, sizes in rows))


if __name__ == "__main__":
    write(HERE / "source" / "bench_data" / "orders.csv", generate(1, 1_200_000))
    write(HERE / "hidden" / "orders.csv", generate(2, 9_000_000))
