"""Independent decimal reference for integer or fractional route seconds."""
from decimal import Decimal
from fractions import Fraction


CENT = Decimal("0.01")


def price_from_legs(base, rate, approach, tow):
    if base is None or rate is None:
        return None
    minutes = (Decimal(str(approach)) + Decimal(str(tow))) / Decimal(60)
    return (Decimal(str(base)) + Decimal(str(rate)) * minutes).quantize(CENT)


def component(value, population, *, equal):
    low, high = min(population), max(population)
    if low == high:
        return Decimal(equal)
    share = Fraction(high - value) / Fraction(high - low)
    return (Decimal(share.numerator * 20) / Decimal(share.denominator)).quantize(CENT)


def order(rows):
    """Rows are (contractor ID, truck ID, historical points, ETA seconds, price)."""
    times = [Decimal(str(eta)) for _, _, _, eta, _ in rows]
    prices = [amount for _, _, _, _, amount in rows if amount is not None]
    scored = []
    for (contractor, truck, historical, eta, price), time in zip(rows, times, strict=True):
        eta_points = component(time, times, equal=20)
        price_points = component(price, prices, equal=0) if price is not None else Decimal(0)
        points = (Decimal(str(historical)) + eta_points + price_points).quantize(CENT)
        scored.append((contractor, truck, points, eta, price))
    return sorted(scored, key=lambda row: (-row[2], row[3], row[0], row[1] or ""))
