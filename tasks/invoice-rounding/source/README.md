# invoicing

Invoice arithmetic for the billing service.

Amounts are strings of decimal currency units (e.g. `"19.99"`); quantities are integers; tax
rates are decimal fractions (e.g. `"0.20"` for 20 %). Per our finance policy every *line* is
rounded to whole cents, half away from zero (0.005 -> 0.01, -0.005 -> -0.01), separately for the
net amount and for the tax, and the invoice totals are the sums of the rounded line amounts.

Run the tests with `python -m pytest tests`.
