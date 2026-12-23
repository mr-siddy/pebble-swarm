# packing

Warehouse helper: products are shipped only in whole packs of fixed sizes (e.g. screws come in
packs of 6, 9 and 20). `min_packs(quantity, pack_sizes)` is the smallest number of packs whose
sizes add up to exactly `quantity` (any pack size may be used any number of times), or `None`
when the quantity cannot be made up exactly. `plan_orders(lines)` answers that for every line of
an order file.

Order files are CSV with a header `sku,quantity,pack_sizes`, the pack sizes separated by spaces.

    python bench.py bench_data/orders.csv

prints a summary of the packing plan for an order file. Run the tests with `python -m pytest tests`.
