Generating packing plans for the warehouse has become painfully slow. For each order line we
compute the fewest packs (of the product's fixed pack sizes) that add up to exactly the ordered
quantity. Small quantities are instant, but lines with larger quantities and several pack sizes
take a very long time, and a full order file now takes far longer than the old ones did.

The code is in the `packing` package; `python bench.py bench_data/orders.csv` plans a sample
order file. Please make planning substantially faster. The answers must stay exactly the same
(including `None` for quantities that can't be made up exactly), and memory use should not grow
much. Don't change the tests, `bench.py` or the sample data.
