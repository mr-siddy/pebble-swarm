from reconcile import Txn, load_transactions, reconcile


def t(id, amount, date="2026-03-01", account="ACC01"):
    return Txn(id, account, date, amount)


def test_simple_match():
    r = reconcile([t("b1", 100), t("b2", 250)], [t("k1", 250), t("k2", 100)])
    assert r.matched == [("b1", "k2"), ("b2", "k1")]
    assert r.unmatched_bank == [] and r.unmatched_books == []


def test_all_fields_must_agree():
    bank = [t("b1", 100, account="ACC02"), t("b2", 100, date="2026-03-02"), t("b3", 101)]
    r = reconcile(bank, [t("k1", 100)])
    assert r.matched == []
    assert r.unmatched_bank == ["b1", "b2", "b3"] and r.unmatched_books == ["k1"]


def test_duplicates_match_earliest_book_entry_once():
    bank = [t("b1", 500), t("b2", 500), t("b3", 500)]
    books = [t("k1", 500), t("k2", 700), t("k3", 500)]
    r = reconcile(bank, books)
    assert r.matched == [("b1", "k1"), ("b2", "k3")]
    assert r.unmatched_bank == ["b3"] and r.unmatched_books == ["k2"]


def test_sample_files():
    bank = load_transactions("bench_data/bank.csv")
    books = load_transactions("bench_data/books.csv")
    r = reconcile(bank, books)
    assert len(r.matched) + len(r.unmatched_bank) == len(bank)
    assert len(r.matched) + len(r.unmatched_books) == len(books)
