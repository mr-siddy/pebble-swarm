import pytest

from pager import get_page, page_count, page_links
from pager.core import PageError


@pytest.mark.parametrize("total,per_page,expected", [
    (0, 10, 1), (1, 10, 1), (9, 10, 1), (10, 10, 1), (11, 10, 2), (20, 10, 2), (21, 10, 3),
    (100, 25, 4), (99, 25, 4), (5, 1, 5), (1, 1, 1), (7, 7, 1), (48, 12, 4), (1000, 50, 20),
])
def test_page_count(total, per_page, expected):
    assert page_count(total, per_page) == expected


@pytest.mark.parametrize("n,per_page", [(30, 10), (12, 4), (6, 3), (50, 25)])
def test_exact_multiple_last_page(n, per_page):
    items = list(range(n))
    last = n // per_page
    page = get_page(items, last, per_page)
    assert page.items == items[-per_page:] and not page.has_next
    assert page.last_index == n
    with pytest.raises(PageError):
        get_page(items, last + 1, per_page)


def test_empty_collection_has_one_empty_page():
    page = get_page([], 1, 10)
    assert page.items == [] and page.total_pages == 1
    assert not page.has_next and not page.has_previous
    assert (page.first_index, page.last_index) == (0, 0)


def test_walking_all_pages_yields_every_item_once():
    for n in range(0, 41):
        for per_page in (1, 3, 5, 8, 10):
            pages = page_count(n, per_page)
            seen = []
            for number in range(1, pages + 1):
                page = get_page(list(range(n)), number, per_page)
                assert page.items or n == 0
                seen.extend(page.items)
            assert seen == list(range(n))


def test_page_links_at_the_end_of_an_exact_multiple():
    total_pages = page_count(60, 10)
    assert page_links(total_pages, total_pages, width=5) == [2, 3, 4, 5, 6]
    assert page_links(5, total_pages, width=3) == [4, 5, 6]


def test_page_links_with_few_pages():
    assert page_links(1, page_count(10, 10), width=5) == [1]
    assert page_links(2, page_count(20, 10), width=5) == [1, 2]
