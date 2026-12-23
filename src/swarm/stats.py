"""Paired-timing statistics for the performance stage."""
from __future__ import annotations

import random
import statistics
from dataclasses import dataclass

RESAMPLES = 10_000


def bootstrap_median_ci(
    values: list[float], seed: int, resamples: int = RESAMPLES, alpha: float = 0.05
) -> tuple[float, float, float]:
    """(lower, median, upper) percentile-bootstrap confidence interval of the median."""
    if len(values) < 2:
        raise ValueError("need at least two values")
    rng = random.Random(seed)
    n = len(values)
    medians = sorted(statistics.median(rng.choices(values, k=n)) for _ in range(resamples))
    lo = medians[int((alpha / 2) * resamples)]
    hi = medians[min(resamples - 1, int((1 - alpha / 2) * resamples))]
    return lo, statistics.median(values), hi


@dataclass(frozen=True)
class PerfDecision:
    verdict: str  # "pass" | "fail" | "inconclusive"
    median_ratio: float
    ci_low: float
    ci_high: float
    mem_ratio: float
    reason: str


def decide(
    base_times: list[float],
    cand_times: list[float],
    base_rss: list[int],
    cand_rss: list[int],
    target_ratio: float,
    mem_ratio_max: float,
    seed: int,
) -> PerfDecision:
    """Spec §8.4: accept if the CI upper bound of the median paired ratio is <= target and
    memory is within bounds; reject if the CI lower bound is > target or memory fails;
    otherwise inconclusive."""
    if not (len(base_times) == len(cand_times) == len(base_rss) == len(cand_rss)):
        raise ValueError("paired samples must have equal length")
    if min(base_times) <= 0 or min(base_rss) <= 0:
        raise ValueError("baseline samples must be positive")
    ratios = [c / b for b, c in zip(base_times, cand_times)]
    lo, med, hi = bootstrap_median_ci(ratios, seed)
    mem = statistics.median(cand_rss) / statistics.median(base_rss)
    if mem > mem_ratio_max:
        return PerfDecision("fail", med, lo, hi, mem, f"memory ratio {mem:.3f} > {mem_ratio_max}")
    if hi <= target_ratio:
        return PerfDecision("pass", med, lo, hi, mem, f"CI upper {hi:.3f} <= target {target_ratio}")
    if lo > target_ratio:
        return PerfDecision("fail", med, lo, hi, mem, f"CI lower {lo:.3f} > target {target_ratio}")
    return PerfDecision("inconclusive", med, lo, hi, mem, f"CI [{lo:.3f}, {hi:.3f}] spans target {target_ratio}")
