from decimal import Decimal

from invoicing import Invoice, Line, format_amount
from invoicing.invoice import line_totals


def test_simple_invoice():
    inv = Invoice().add(Line("Widget", 2, "10.00", "0.20")).add(Line("Gadget", 1, "5.50", "0.20"))
    assert inv.net == Decimal("25.50")
    assert inv.tax == Decimal("5.10")
    assert inv.gross == Decimal("30.60")


def test_discounted_line():
    t = line_totals(Line("Service", 3, "40.00", "0.10", discount="0.25"))
    assert (t.net, t.tax) == (Decimal("90.00"), Decimal("9.00"))


def test_half_cent_line_rounds_up():
    # Reported by finance: 3 x 0.875 = 2.625 must be billed as 2.63, like the accounting system does.
    t = line_totals(Line("Sticker", 3, "0.875"))
    assert t.net == Decimal("2.63")


def test_format_amount():
    assert format_amount(Decimal("1234.5")) == "1,234.50 EUR"
    assert format_amount(Decimal("-3.2"), "USD") == "-3.20 USD"
