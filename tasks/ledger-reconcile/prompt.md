The nightly bank reconciliation job has become very slow. It was fine when we had a few hundred
transactions a day, but now that both the bank export and our books have several thousand rows
it takes far too long, and it will only get worse as volume grows.

The matching code is in the `reconcile` package; `python bench.py bench_data/bank.csv
bench_data/books.csv` runs a reconciliation on a sample export. Please make reconciliation
substantially faster on large inputs. The results must stay exactly the same (which bank
transaction is matched to which book entry, and the order of every list), and memory use should
not grow much. Don't change the tests, `bench.py` or the sample data.
