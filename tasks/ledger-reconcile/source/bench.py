"""Reconcile two CSV files and print a deterministic summary: python bench.py BANK BOOKS"""
import hashlib
import sys

from reconcile import load_transactions, reconcile


def main(bank_path: str, books_path: str) -> None:
    result = reconcile(load_transactions(bank_path), load_transactions(books_path))
    digest = hashlib.sha256(repr((result.matched, result.unmatched_bank, result.unmatched_books))
                            .encode()).hexdigest()
    print(f"matched={len(result.matched)} unmatched_bank={len(result.unmatched_bank)} "
          f"unmatched_books={len(result.unmatched_books)} sha256={digest}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
