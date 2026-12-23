# pager

Small pagination helpers used by the admin UI's list views.

- `page_count(total, per_page)`: how many pages a collection of `total` items needs.
- `get_page(items, page, per_page)`: the items on a 1-based page plus navigation metadata.
- `page_links(current, total_pages, width)`: the page numbers shown in the pager bar.

Run the tests with `python -m pytest tests`.
