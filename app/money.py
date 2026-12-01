"""Money handling: Decimal in, integer minor units stored, never floats."""
from decimal import Decimal, InvalidOperation

# currency -> minor-unit exponent
CURRENCIES = {"USD": 2, "EUR": 2, "GBP": 2, "INR": 2, "CHF": 2, "AUD": 2, "CAD": 2, "JPY": 0}
MAX_MINOR = 10**12  # keeps SUM() far from int64 overflow


def parse_amount(value, currency: str) -> int:
    """Return minor units or raise ValueError with a human message."""
    if isinstance(value, bool) or value is None or not isinstance(value, (str, int, float)):
        raise ValueError("amount must be a number or numeric string")
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError("amount is not a valid number")
    if not d.is_finite():
        raise ValueError("amount must be finite")
    if d <= 0:
        raise ValueError("amount must be greater than zero")
    minor = d.scaleb(CURRENCIES[currency])
    if minor != minor.to_integral_value():
        raise ValueError(f"amount has more than {CURRENCIES[currency]} decimal places for {currency}")
    minor = int(minor)
    if minor > MAX_MINOR:
        raise ValueError("amount exceeds the maximum allowed")
    return minor


def format_amount(minor: int, currency: str) -> str:
    exp = CURRENCIES.get(currency, 2)
    return f"{Decimal(minor).scaleb(-exp):.{exp}f}"
