# metrics

Rolling statistics over per-minute request counts, used by the alerting job.

`rolling(values, window)` returns, for every *full* window of `window` consecutive values (in
order, the first one ending at index `window - 1`), the window's sum, maximum and minimum.
`report(values, windows)` computes that for several window sizes.

    python bench.py bench_data/requests.txt

prints a summary for the windows used by alerting (1 hour, 6 hours, 1 day).
Run the tests with `python -m pytest tests`.
