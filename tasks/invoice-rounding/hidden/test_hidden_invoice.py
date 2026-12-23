from decimal import Decimal

import pytest

from invoicing import Invoice, Line, format_amount
from invoicing.invoice import line_totals

D = Decimal


@pytest.mark.parametrize("qty,price,rate,discount,net,tax", [
    (3, "0.875", "0", "0", "2.63", "0.00"),
    (1, "2.675", "0", "0", "2.68", "0.00"),
    (1, "1.005", "0", "0", "1.01", "0.00"),
    (1, "0.125", "0", "0", "0.13", "0.00"),
    (7, "0.145", "0", "0", "1.02", "0.00"),
    (5, "0.333", "0", "0", "1.67", "0.00"),
    (1, "12.345", "0", "0", "12.35", "0.00"),
    (1000, "0.0105", "0.2", "0", "10.50", "2.10"),
    (1, "10.05", "0.05", "0", "10.05", "0.50"),
    (1, "0.50", "0.21", "0", "0.50", "0.11"),
    (1, "4.35", "0.10", "0", "4.35", "0.44"),
    (1, "8.45", "0.07", "0", "8.45", "0.59"),
    (1, "33.30", "0.075", "0", "33.30", "2.50"),
    (3, "1.15", "0", "0.5", "1.73", "0.00"),
    (2, "4.99", "0.19", "0.15", "8.48", "1.61"),
    (1, "19.99", "0.20", "0.125", "17.49", "3.50"),
])
def test_line_rounding_half_up(qty, price, rate, discount, net, tax):
    t = line_totals(Line("item", qty, price, rate, discount))
    assert (t.net, t.tax) == (D(net), D(tax))


@pytest.mark.parametrize("qty,price,rate,net,tax", [
    (-1, "2.675", "0", "-2.68", "0.00"),
    (1, "-1.005", "0", "-1.01", "0.00"),
    (-3, "0.875", "0.2", "-2.63", "-0.53"),
    (1, "-4.35", "0.10", "-4.35", "-0.44"),
])
def test_credit_lines_round_away_from_zero(qty, price, rate, net, tax):
    t = line_totals(Line("credit", qty, price, rate))
    assert (t.net, t.tax) == (D(net), D(tax))


def test_invoice_totals_are_sums_of_rounded_lines():
    inv = Invoice()
    for _ in range(3):
        inv.add(Line("Sticker", 1, "0.125", "0.20"))  # each line: 0.13 net, 0.03 tax
    assert inv.net == D("0.39") and inv.tax == D("0.09") and inv.gross == D("0.48")


def test_invoice_with_credit_note():
    inv = Invoice(currency="USD")
    inv.add(Line("Plan", 1, "49.995", "0.10")).add(Line("Refund", -1, "10.005", "0.10"))
    assert inv.net == D("39.99")
    assert inv.tax == D("4.00")
    assert format_amount(inv.gross, inv.currency) == "43.99 USD"


def test_amounts_are_exact_decimals():
    t = line_totals(Line("Bulk", 100000, "0.10", "0.20"))
    assert (t.net, t.tax, t.gross) == (D("10000.00"), D("2000.00"), D("12000.00"))
    assert str(t.net) == "10000.00" and str(t.tax) == "2000.00"
