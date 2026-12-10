"""Liberty (New York Water) residential pricing: what a number of gallons over a number of days costs at
the rates in LIBERTY_RATES. Monthly amounts (the service charge, tier sizes) are scaled to the days."""

from __future__ import annotations

MONTH_DAYS = 30.4


def cost(gallons: float, days: float, rates: dict) -> float:
    share = days / MONTH_DAYS
    usage = 0.0
    if "tiers" in rates:
        left, below = gallons, 0.0
        for upto, price in rates["tiers"]:
            size = left if upto is None else max(0.0, upto * share - below)
            used = min(left, size)
            usage += used / 1000 * price
            left -= used
            below = (upto or 0) * share
            if left <= 0:
                break
    else:
        usage = gallons / 1000 * rates["per_1000_gal"]
    subtotal = rates["service_charge"] * share + usage
    subtotal *= 1 + rates.get("surcharge_pct", 0) / 100
    return round(subtotal * (1 + rates.get("tax_pct", 0) / 100), 2)
