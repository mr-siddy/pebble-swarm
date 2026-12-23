Our alerting job computes rolling request statistics (sum, peak and low) over 1-hour, 6-hour and
1-day windows of per-minute request counts. Since we started keeping a few weeks of history, the
job takes much longer than it should, and the larger the window the slower it gets.

The code is in the `metrics` package; `python bench.py bench_data/requests.txt` runs the
alerting windows over a sample series. Please make the rolling statistics substantially faster
for long series and large windows. The results must stay exactly the same, and memory use should
not grow much. Don't change the tests, `bench.py` or the sample data.
