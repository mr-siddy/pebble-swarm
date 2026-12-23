Finance found that some of our invoices disagree with the accounting system by a cent here and
there. One example they sent: a line of 3 stickers at 0.875 EUR each should be 2.63 EUR net, but
our invoice says 2.62 EUR. They say it happens with other amounts and with tax and discounts too,
not just this one line, and with credit notes (negative lines).

The rounding policy is described in README.md. The invoice code is in the `invoicing` package.
Please fix the calculation so invoices always follow the policy. Don't change the tests.
