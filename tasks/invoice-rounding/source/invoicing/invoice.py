"""Invoice arithmetic. See README.md for the rounding policy."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass(frozen=True)
class Line:
    description: str
    quantity: int
    unit_price: str           # decimal string, e.g. "19.99"; negative for credits
    tax_rate: str = "0"       # decimal fraction, e.g. "0.20"
    discount: str = "0"       # decimal fraction off the line's net amount, e.g. "0.10"


@dataclass(frozen=True)
class LineTotals:
    net: Decimal
    tax: Decimal

    @property
    def gross(self) -> Decimal:
        return self.net + self.tax


def _cents(value: float) -> Decimal:
    return Decimal(str(round(value, 2))).quantize(Decimal("0.01"))


def line_totals(line: Line) -> LineTotals:
    net = _cents(line.quantity * float(line.unit_price) * (1 - float(line.discount)))
    tax = _cents(float(net) * float(line.tax_rate))
    return LineTotals(net, tax)


@dataclass
class Invoice:
    currency: str = "EUR"
    lines: list[Line] = field(default_factory=list)

    def add(self, line: Line) -> "Invoice":
        self.lines.append(line)
        return self

    def totals(self) -> list[LineTotals]:
        return [line_totals(line) for line in self.lines]

    @property
    def net(self) -> Decimal:
        return sum((t.net for t in self.totals()), Decimal("0.00"))

    @property
    def tax(self) -> Decimal:
        return sum((t.tax for t in self.totals()), Decimal("0.00"))

    @property
    def gross(self) -> Decimal:
        return self.net + self.tax


def format_amount(amount: Decimal, currency: str = "EUR") -> str:
    sign = "-" if amount < 0 else ""
    return f"{sign}{abs(amount):,.2f} {currency}"
