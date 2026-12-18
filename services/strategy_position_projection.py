"""Shared normalization for signed strategy-owned fill quantities."""

import math


def signed_fill_quantity(side: object, quantity: object) -> float | None:
    """Return signed quantity for a valid buy/sell fill, otherwise unknown."""
    if (
        not isinstance(side, str)
        or isinstance(quantity, bool)
        or not isinstance(quantity, (str, int, float))
    ):
        return None
    try:
        amount = float(quantity)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(amount) or amount <= 0:
        return None
    action = side.strip().upper()
    if action == "BUY":
        return amount
    if action == "SELL":
        return -amount
    return None
