"""Bank-to-books reconciliation. See README.md for the matching rules."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Txn:
    id: str
    account: str
    date: str          # ISO date, e.g. "2026-03-14"
    amount_cents: int


@dataclass(frozen=True)
class Reconciliation:
    matched: list[tuple[str, str]]   # (bank id, book id), in bank order
    unmatched_bank: list[str]        # bank ids, in bank order
    unmatched_books: list[str]       # book ids, in book order


def load_transactions(path: str | Path) -> list[Txn]:
    with open(path, newline="", encoding="utf-8") as f:
        return [Txn(row["id"], row["account"], row["date"], int(row["amount_cents"]))
                for row in csv.DictReader(f)]


def same_transaction(bank: Txn, book: Txn) -> bool:
    return (bank.account == book.account and bank.date == book.date
            and bank.amount_cents == book.amount_cents)


def reconcile(bank: list[Txn], books: list[Txn]) -> Reconciliation:
    remaining = list(books)
    matched: list[tuple[str, str]] = []
    unmatched_bank: list[str] = []
    for txn in bank:
        for entry in remaining:
            if same_transaction(txn, entry):
                matched.append((txn.id, entry.id))
                remaining.remove(entry)
                break
        else:
            unmatched_bank.append(txn.id)
    return Reconciliation(matched, unmatched_bank, [entry.id for entry in remaining])
