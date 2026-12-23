import pytest

from metrics import Window, load_series, report, rolling


def test_small_series():
    assert rolling([3, 1, 4, 1, 5], 3) == [
        Window(2, 8, 4, 1), Window(3, 6, 4, 1), Window(4, 10, 5, 1)]


def test_window_of_one():
    assert rolling([7, 2], 1) == [Window(0, 7, 7, 7), Window(1, 2, 2, 2)]


def test_series_shorter_than_window():
    assert rolling([1, 2], 5) == []


def test_invalid_window():
    with pytest.raises(ValueError):
        rolling([1], 0)


def test_report_on_sample():
    values = load_series("bench_data/requests.txt")
    result = report(values, (60, 360))
    assert len(result[60]) == len(values) - 59
    first = result[360][0]
    assert first.total == sum(values[:360]) and first.peak == max(values[:360])
