"""Pagination helpers for list views.

Pages are numbered from 1. An empty collection has a single (empty) page 1, so a list view can
always render "page 1 of 1".
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence, TypeVar

T = TypeVar("T")


class PageError(ValueError):
    pass


@dataclass(frozen=True)
class Page:
    items: list
    number: int
    per_page: int
    total_pages: int
    total_items: int

    @property
    def has_previous(self) -> bool:
        return self.number > 1

    @property
    def has_next(self) -> bool:
        return self.number < self.total_pages

    @property
    def first_index(self) -> int:
        """1-based position of the first item on this page (0 when the page is empty)."""
        return (self.number - 1) * self.per_page + 1 if self.items else 0

    @property
    def last_index(self) -> int:
        """1-based position of the last item on this page (0 when the page is empty)."""
        return (self.number - 1) * self.per_page + len(self.items) if self.items else 0


def page_count(total: int, per_page: int) -> int:
    """Number of pages needed to show `total` items, `per_page` at a time (at least 1)."""
    if per_page < 1:
        raise PageError("per_page must be >= 1")
    if total < 0:
        raise PageError("total must be >= 0")
    return total // per_page + 1


def get_page(items: Sequence[T], page: int, per_page: int) -> Page:
    """Return 1-based page `page` of `items`. Raises PageError for pages out of range."""
    total_pages = page_count(len(items), per_page)
    if not 1 <= page <= total_pages:
        raise PageError(f"page {page} out of range 1..{total_pages}")
    start = (page - 1) * per_page
    return Page(list(items[start:start + per_page]), page, per_page, total_pages, len(items))


def page_links(current: int, total_pages: int, width: int = 5) -> list[int]:
    """Page numbers for the pager bar: at most `width` consecutive pages around `current`,
    shifted so the window never runs past page 1 or `total_pages`."""
    if width < 1:
        raise PageError("width must be >= 1")
    if not 1 <= current <= total_pages:
        raise PageError(f"page {current} out of range 1..{total_pages}")
    width = min(width, total_pages)
    start = current - width // 2
    start = max(1, min(start, total_pages - width + 1))
    return list(range(start, start + width))
