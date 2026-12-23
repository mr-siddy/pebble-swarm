"""Regenerate this task's data files (not part of the task digest; kept for provenance).

    python gen_corpus.py   # writes source/bench_data/*.csv (public) and hidden/*.csv
"""
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent


def generate(seed: int, n: int) -> tuple[list[tuple], list[tuple]]:
    rng = random.Random(seed)
    accounts = [f"ACC{i:02d}" for i in range(1, 9)]
    common = [999, 1999, 4999, 10000, 25000]
    books = []
    for i in range(n):
        amount = rng.choice(common) if rng.random() < 0.3 else rng.randint(100, 500000)
        books.append((f"K{i:05d}", rng.choice(accounts), f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}", amount))
    bank = []
    for i, (_, account, date, amount) in enumerate(books):
        r = rng.random()
        if r < 0.8:
            bank.append((f"B{i:05d}", account, date, amount))
        elif r < 0.9:  # near miss: off by a cent
            bank.append((f"B{i:05d}", account, date, amount + rng.choice((-1, 1))))
    rng.shuffle(bank)
    return bank, books


def write(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("id,account,date,amount_cents\n" + "".join(",".join(map(str, r)) + "\n" for r in rows))


if __name__ == "__main__":
    for where, seed, n in ((HERE / "source" / "bench_data", 1, 1500), (HERE / "hidden", 2, 4000)):
        bank, books = generate(seed, n)
        write(where / "bank.csv", bank)
        write(where / "books.csv", books)
