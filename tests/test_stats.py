import pytest

from swarm.stats import bootstrap_median_ci, decide

BASE = [1.0] * 20
RSS = [100] * 20


def test_ci_brackets_median_and_is_deterministic():
    values = [0.7, 0.72, 0.69, 0.71, 0.75, 0.68, 0.7, 0.73, 0.7, 0.71]
    lo, med, hi = bootstrap_median_ci(values, seed=1)
    assert lo <= med <= hi
    assert bootstrap_median_ci(values, seed=1) == (lo, med, hi)


def test_ci_needs_two_values():
    with pytest.raises(ValueError):
        bootstrap_median_ci([1.0], seed=0)


def test_clear_speedup_passes():
    d = decide(BASE, [0.6 + 0.01 * (i % 3) for i in range(20)], RSS, RSS, 0.8, 1.05, seed=0)
    assert d.verdict == "pass" and d.ci_high <= 0.8


def test_no_speedup_fails():
    d = decide(BASE, [0.98 + 0.01 * (i % 3) for i in range(20)], RSS, RSS, 0.8, 1.05, seed=0)
    assert d.verdict == "fail" and d.ci_low > 0.8


def test_noisy_result_is_inconclusive():
    cand = [0.5, 1.1] * 10
    d = decide(BASE, cand, RSS, RSS, 0.8, 1.05, seed=0)
    assert d.verdict == "inconclusive"


def test_memory_regression_fails_even_if_fast():
    d = decide(BASE, [0.5] * 20, RSS, [110] * 20, 0.8, 1.05, seed=0)
    assert d.verdict == "fail" and "memory" in d.reason


def test_mismatched_lengths_rejected():
    with pytest.raises(ValueError):
        decide(BASE, [0.5] * 19, RSS, RSS, 0.8, 1.05, seed=0)
