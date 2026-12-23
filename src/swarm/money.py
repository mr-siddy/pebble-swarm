"""Pure money helpers. All amounts are integer micro-dollars."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

MICROS_PER_USD = 1_000_000
TOKENS_PER_MTOK = 1_000_000


def usd_to_micros(usd: str | int | float) -> int:
    """Exact conversion; rejects bool, non-finite, negative, or sub-micro precision."""
    if isinstance(usd, bool):
        raise ValueError("usd must not be a bool")
    try:
        dec = Decimal(str(usd))
    except InvalidOperation as e:
        raise ValueError(f"invalid usd amount: {usd!r}") from e
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"usd must be finite and >= 0: {usd!r}")
    micros = dec * MICROS_PER_USD
    if micros != micros.to_integral_value():
        raise ValueError(f"usd has more than 6 decimal places: {usd!r}")
    return int(micros)


def format_micros(micros: int) -> str:
    sign = "-" if micros < 0 else ""
    m = abs(micros)
    return f"{sign}${m // MICROS_PER_USD}.{m % MICROS_PER_USD:06d}"


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def __post_init__(self) -> None:
        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")


@dataclass(frozen=True)
class Rate:
    """Prices in micro-dollars per million tokens."""
    input_per_mtok: int
    output_per_mtok: int
    cache_read_per_mtok: int = 0
    cache_write_per_mtok: int = 0

    def __post_init__(self) -> None:
        for name in ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")


def price(usage: Usage, rate: Rate) -> int:
    """Cost in micros, rounded up so metering never under-charges. Without a price of their own,
    tokens written to the cache cost what other input does."""
    total = (
        usage.input_tokens * rate.input_per_mtok
        + usage.output_tokens * rate.output_per_mtok
        + usage.cache_read_tokens * rate.cache_read_per_mtok
        + usage.cache_write_tokens * (rate.cache_write_per_mtok or rate.input_per_mtok)
    )
    return -(-total // TOKENS_PER_MTOK)


def fits(committed: int, new_hold: int, cap: int) -> bool:
    """The money rule: committed + new_hold <= cap.

    `cap` is the full job cap and `committed` already includes the grading
    reserve hold, which is why this equals the spec's
    `settled + holds + new <= cap - reserve`.
    """
    return new_hold >= 0 and committed + new_hold <= cap
