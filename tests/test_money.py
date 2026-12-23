import pytest

from swarm.money import Rate, Usage, fits, format_micros, price, usd_to_micros


def test_usd_to_micros():
    assert usd_to_micros("25") == 25_000_000
    assert usd_to_micros("0.10") == 100_000
    assert usd_to_micros(0.000001) == 1


def test_format_micros():
    assert format_micros(1_500_000) == "$1.500000"
    assert format_micros(7) == "$0.000007"
    assert format_micros(-2_000_000) == "-$2.000000"


def test_price_sums_all_token_kinds():
    rate = Rate(input_per_mtok=3_000_000, output_per_mtok=15_000_000,
                cache_read_per_mtok=300_000, cache_write_per_mtok=3_750_000)
    usage = Usage(input_tokens=1_000_000, output_tokens=100_000,
                  cache_read_tokens=1_000_000, cache_write_tokens=0)
    assert price(usage, rate) == 3_000_000 + 1_500_000 + 300_000


def test_price_rounds_up():
    assert price(Usage(input_tokens=1), Rate(input_per_mtok=1, output_per_mtok=0)) == 1
    assert price(Usage(), Rate(input_per_mtok=5, output_per_mtok=5)) == 0


def test_negative_usage_rejected():
    with pytest.raises(ValueError):
        Usage(input_tokens=-1)


def test_fits():
    assert fits(committed=4_000_000, new_hold=1_000_000, cap=5_000_000)
    assert not fits(committed=4_000_001, new_hold=1_000_000, cap=5_000_000)
    assert not fits(committed=0, new_hold=-1, cap=5_000_000)


@pytest.mark.parametrize("bad", [True, False, -1, "-0.5", float("nan"), float("inf"), "NaN", "abc", "0.0000005"])
def test_usd_to_micros_rejects_invalid(bad):
    with pytest.raises(ValueError):
        usd_to_micros(bad)


def test_usd_to_micros_smallest_unit():
    assert usd_to_micros("0.000001") == 1


def test_negative_rate_rejected():
    with pytest.raises(ValueError):
        Rate(input_per_mtok=-1, output_per_mtok=0)
    with pytest.raises(ValueError):
        Rate(input_per_mtok=0, output_per_mtok=0, cache_write_per_mtok=-1)


def test_a_cache_write_without_its_own_price_costs_what_input_does():
    assert price(Usage(cache_write_tokens=1_000_000), Rate(input_per_mtok=5, output_per_mtok=9)) == 5
    assert price(Usage(cache_write_tokens=1_000_000), Rate(input_per_mtok=5, output_per_mtok=9, cache_write_per_mtok=6)) == 6
