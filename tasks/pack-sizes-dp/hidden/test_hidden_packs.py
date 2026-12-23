import itertools

import pytest

from packing import OrderLine, min_packs, plan_orders


def brute_force(quantity, sizes):
    for n in range(quantity // min(sizes) + 1):
        for combo in itertools.combinations_with_replacement(sizes, n):
            if sum(combo) == quantity:
                return n
    return None


@pytest.mark.parametrize("quantity,sizes,expected", [
    (0, (5,), 0), (5, (5,), 1), (4, (5,), None), (1, (2, 3), None), (6, (4, 6), 1),
    (30, (7, 11, 13), None), (31, (7, 11, 13), 3), (25, (3, 10, 12), 3), (11, (2, 4), None), (100, (1,), 100),
    (17, (20, 6, 9), None), (21, (20, 6, 9), 3), (18, (9, 9, 6), 2), (12, (10, 3), 4),
])
def test_known_answers(quantity, sizes, expected):
    assert min_packs(quantity, sizes) == expected


def test_unsorted_and_duplicate_sizes_and_lists():
    assert min_packs(29, [20, 9, 6, 9]) == 2
    assert min_packs(29, (6, 9, 20)) == 2


def test_agrees_with_brute_force():
    for sizes in [(2, 5), (3, 7, 8), (4, 6, 15), (5, 9, 11, 13), (6, 10, 14)]:
        for quantity in range(0, 41):
            assert min_packs(quantity, sizes) == brute_force(quantity, sizes), (quantity, sizes)


@pytest.mark.parametrize("quantity,sizes", [(-3, (2,)), (5, ()), (5, (3, -1)), (5, (0,))])
def test_invalid_input(quantity, sizes):
    with pytest.raises(ValueError):
        min_packs(quantity, sizes)


def test_plan_orders_keeps_line_order():
    lines = [OrderLine("b", 7, (6, 9, 20)), OrderLine("a", 0, (3,)), OrderLine("c", 40, (6, 9, 20))]
    assert plan_orders(lines) == [("b", None), ("a", 0), ("c", 2)]
