import random

from reconcile import Txn, reconcile


def oracle(bank, books):
    """Straightforward reference implementation of the matching rules in README.md."""
    used = [False] * len(books)
    matched, unmatched_bank = [], []
    for b in bank:
        for i, k in enumerate(books):
            if not used[i] and (k.account, k.date, k.amount_cents) == (b.account, b.date, b.amount_cents):
                used[i] = True
                matched.append((b.id, k.id))
                break
        else:
            unmatched_bank.append(b.id)
    return matched, unmatched_bank, [k.id for k, u in zip(books, used) if not u]


def test_empty_inputs():
    r = reconcile([], [])
    assert (r.matched, r.unmatched_bank, r.unmatched_books) == ([], [], [])
    r = reconcile([Txn("b", "A", "2026-01-01", 1)], [])
    assert r.unmatched_bank == ["b"] and r.matched == []
    r = reconcile([], [Txn("k", "A", "2026-01-01", 1)])
    assert r.unmatched_books == ["k"]


def test_negative_and_zero_amounts():
    bank = [Txn("b1", "A", "2026-01-01", -500), Txn("b2", "A", "2026-01-01", 0)]
    books = [Txn("k1", "A", "2026-01-01", 0), Txn("k2", "A", "2026-01-01", -500)]
    r = reconcile(bank, books)
    assert r.matched == [("b1", "k2"), ("b2", "k1")]


def test_same_book_entry_is_never_matched_twice():
    books = [Txn("k1", "A", "2026-01-01", 10), Txn("k2", "A", "2026-01-01", 10)]
    bank = [Txn(f"b{i}", "A", "2026-01-01", 10) for i in range(4)]
    r = reconcile(bank, books)
    assert r.matched == [("b0", "k1"), ("b1", "k2")]
    assert r.unmatched_bank == ["b2", "b3"] and r.unmatched_books == []


def test_inputs_are_not_modified():
    books = [Txn("k1", "A", "2026-01-01", 10)]
    bank = [Txn("b1", "A", "2026-01-01", 10)]
    reconcile(bank, books)
    assert books == [Txn("k1", "A", "2026-01-01", 10)] and len(bank) == 1


def test_matches_reference_rules_on_random_data():
    rng = random.Random(1234)
    for _ in range(40):
        n = rng.randint(0, 60)
        books = [Txn(f"k{i}", rng.choice("AB"), f"2026-01-0{rng.randint(1, 3)}", rng.choice((5, 7, 9, -5)))
                 for i in range(n)]
        bank = [Txn(f"b{i}", rng.choice("AB"), f"2026-01-0{rng.randint(1, 3)}", rng.choice((5, 7, 9, -5)))
                for i in range(rng.randint(0, 60))]
        r = reconcile(bank, books)
        assert (r.matched, r.unmatched_bank, r.unmatched_books) == oracle(bank, books)
