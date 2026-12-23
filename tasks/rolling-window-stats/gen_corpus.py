"""Regenerate this task's data files (not part of the task digest; kept for provenance).

    python gen_corpus.py   # writes source/bench_data/requests.txt (public) and hidden/requests.txt
"""
import math
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent


def generate(seed: int, minutes: int) -> list[int]:
    rng = random.Random(seed)
    out = []
    for m in range(minutes):
        daily = 400 + 300 * math.sin(2 * math.pi * (m % 1440) / 1440)
        spike = rng.randint(500, 3000) if rng.random() < 0.002 else 0
        out.append(max(0, int(daily + rng.gauss(0, 60)) + spike))
    return out


if __name__ == "__main__":
    for path, seed, minutes in ((HERE / "source" / "bench_data" / "requests.txt", 1, 6000),
                                (HERE / "hidden" / "requests.txt", 2, 30000)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{v}\n" for v in generate(seed, minutes)))
