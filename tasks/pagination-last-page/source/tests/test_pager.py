import pytest

from pager import get_page, page_count, page_links
from pager.core import PageError


def test_partial_last_page():
    assert page_count(23, 10) == 3
    page = get_page(list(range(23)), 3, 10)
    assert page.items == [20, 21, 22]
    assert not page.has_next and page.has_previous
    assert (page.first_index, page.last_index) == (21, 23)


def test_first_page():
    page = get_page(list("abcdefg"), 1, 3)
    assert page.items == ["a", "b", "c"]
    assert page.has_next and not page.has_previous


def test_full_last_page_has_no_next():
    # 20 orders, 10 per page: page 2 is the last one; the UI must not offer an empty page 3.
    page = get_page(list(range(20)), 2, 10)
    assert page.items == list(range(10, 20))
    assert not page.has_next


def test_out_of_range_page():
    with pytest.raises(PageError):
        get_page([1, 2, 3], 0, 2)


def test_page_links_in_the_middle():
    assert page_links(6, 12, width=5) == [4, 5, 6, 7, 8]
    assert page_links(1, 12, width=5) == [1, 2, 3, 4, 5]
