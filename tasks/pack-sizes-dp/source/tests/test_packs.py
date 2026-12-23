import pytest

from packing import OrderLine, load_orders, min_packs, plan_orders


def test_exact_quantities():
    assert min_packs(20, (6, 9, 20)) == 1
    assert min_packs(15, (6, 9, 20)) == 2
    assert min_packs(26, (6, 9, 20)) == 2
    assert min_packs(0, (6, 9, 20)) == 0


def test_impossible_quantity():
    assert min_packs(7, (6, 9, 20)) is None
    assert min_packs(43, (6, 9, 20)) is None


def test_greedy_is_not_enough():
    assert min_packs(12, (1, 6, 9)) == 2  # 6 + 6, not 9 + 1 + 1 + 1


def test_invalid_input():
    with pytest.raises(ValueError):
        min_packs(-1, (6,))
    with pytest.raises(ValueError):
        min_packs(5, (0, 5))


def test_plan_sample_orders():
    lines = load_orders("bench_data/orders.csv")
    plan = plan_orders(lines)
    assert [sku for sku, _ in plan] == [line.sku for line in lines]
    assert plan_orders([OrderLine("x", 18, (6, 9))]) == [("x", 2)]
