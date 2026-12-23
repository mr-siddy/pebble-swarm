# reconcile

Matches the bank's transaction export against the transactions recorded in our books.

A bank transaction matches a book entry when account, booking date and amount (in cents) are all
equal. Each book entry can be matched at most once. Bank transactions are processed in file
order and each takes the *earliest* (in file order) still-unmatched book entry it matches.

Input files are CSV with a header `id,account,date,amount_cents`.

    python bench.py bench_data/bank.csv bench_data/books.csv

prints a summary of a reconciliation run. Run the tests with `python -m pytest tests`.
