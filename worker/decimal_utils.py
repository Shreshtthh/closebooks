"""Strict cent-exact Decimal utilities. Never use IEEE-754 float for money."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

_MONEY_CLEAN_RE = re.compile(r"[,$\s]")


def to_cents(value: str | int | Decimal) -> Decimal:
    """Parse a string/int/Decimal currency value to an exact 2-decimal-place Decimal.

    Rejects floats explicitly so float drift can never sneak into reconciliation math.
    Supports parenthesized negatives like '(142.50)' and leading/trailing minus signs.
    """
    if isinstance(value, float):
        raise TypeError("Float currency values are forbidden in CloseBooks; pass str or Decimal")
    if isinstance(value, Decimal):
        return value.quantize(CENT, rounding=ROUND_HALF_UP)
    if isinstance(value, int):
        return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)
    if not isinstance(value, str):
        raise ValueError(f"Unsupported currency type: {type(value)!r}")

    raw = value.strip()
    if not raw:
        raise ValueError("Empty currency string")

    negative = False
    if raw.startswith("(") and raw.endswith(")"):
        negative = True
        raw = raw[1:-1].strip()
    if raw.endswith("-"):
        negative = True
        raw = raw[:-1].strip()
    if raw.startswith("-"):
        negative = True
        raw = raw[1:].strip()
    elif raw.startswith("+"):
        raw = raw[1:].strip()

    cleaned = _MONEY_CLEAN_RE.sub("", raw)
    if not re.fullmatch(r"\d+(?:\.\d{1,4})?", cleaned):
        raise ValueError(f"Invalid currency literal: {value!r}")

    try:
        dec = Decimal(cleaned).quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid Decimal literal: {value!r}") from exc

    return -dec if negative and dec != ZERO else dec


def fmt_usd(amount: Decimal) -> str:
    """Format a Decimal as '$1,342.60' or '-$142.50'."""
    q = to_cents(amount)
    sign = "-" if q < ZERO else ""
    return f"{sign}${abs(q):,.2f}"
