import random

from metrics import Window, report, rolling


def oracle(values, window):
    return [Window(end, sum(values[end - window + 1:end + 1]), max(values[end - window + 1:end + 1]),
                   min(values[end - window + 1:end + 1])) for end in range(window - 1, len(values))]


def test_empty_series():
    assert rolling([], 3) == [] and report([], (1, 5)) == {1: [], 5: []}


def test_window_equal_to_length():
    assert rolling([4, 9, 2], 3) == [Window(2, 15, 9, 2)]


def test_plateaus_and_repeated_extremes():
    values = [5, 5, 5, 1, 1, 9, 9, 9, 0, 0]
    for w in range(1, len(values) + 1):
        assert rolling(values, w) == oracle(values, w)


def test_monotonic_series():
    up, down = list(range(50)), list(range(50, 0, -1))
    for w in (1, 2, 7, 50):
        assert rolling(up, w) == oracle(up, w)
        assert rolling(down, w) == oracle(down, w)


def test_negative_values_and_tuples():
    values = (3, -2, -7, 4, -1, 0, -9)
    assert rolling(values, 3) == oracle(list(values), 3)


def test_matches_definition_on_random_series():
    rng = random.Random(99)
    for _ in range(60):
        values = [rng.randint(-20, 1000) for _ in range(rng.randint(0, 120))]
        w = rng.randint(1, 40)
        assert rolling(values, w) == oracle(values, w)
    values = [rng.randint(0, 3) for _ in range(500)]
    assert report(values, (1, 60, 360)) == {w: oracle(values, w) for w in (1, 60, 360)}
