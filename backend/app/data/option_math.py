"""Option math shared by the market data providers: Black-Scholes price,
implied volatility and delta, and weekly-expiration filtering."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

from app.market.session import is_us_equity_trading_day
from app.models.domain import OptionRight


def _norm_cdf(x: float) -> float:
    """Abramowitz & Stegun approximation of the standard normal CDF."""
    t = 1.0 / (1.0 + 0.2316419 * abs(x))
    poly = t * (0.319381530 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))))
    pdf  = math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)
    result = 1.0 - pdf * poly
    return result if x >= 0 else 1.0 - result


_RISK_FREE_RATE = 0.04
_DEFAULT_IV = 0.35


def _years_to_expiry(expiry: datetime, now: datetime) -> float:
    """Calendar time to the 4pm ET close on expiration day, in years.

    20:00 UTC is the close during daylight time (21:00 in winter); the
    hour's difference barely moves delta. Floored at one hour so 0DTE
    contracts still get a delta.
    """
    close = expiry.replace(hour=20, minute=0, second=0, microsecond=0)
    return max((close - now).total_seconds(), 3600.0) / (365.0 * 86400.0)


def _bs_price(spot: float, strike: float, T: float, right: OptionRight, iv: float,
              r: float = _RISK_FREE_RATE) -> float:
    sqrt_t = math.sqrt(T)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * T) / (iv * sqrt_t)
    d2 = d1 - iv * sqrt_t
    disc = math.exp(-r * T)
    if right == OptionRight.CALL:
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _implied_vol(price: float, spot: float, strike: float, T: float,
                 right: OptionRight, r: float = _RISK_FREE_RATE) -> float | None:
    """Black-Scholes implied volatility by bisection; None if the price is
    outside what any volatility from 1% to 500% can produce (e.g. a stale
    quote below intrinsic value)."""
    if price <= 0 or spot <= 0 or strike <= 0 or T <= 0:
        return None
    lo, hi = 0.01, 5.0
    try:
        if not (_bs_price(spot, strike, T, right, lo, r) <= price <= _bs_price(spot, strike, T, right, hi, r)):
            return None
        for _ in range(60):
            mid = (lo + hi) / 2
            if _bs_price(spot, strike, T, right, mid, r) < price:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _estimate_delta(
    spot: float,
    strike: float,
    T: float,
    right: OptionRight,
    price: float = 0.0,
    r: float = _RISK_FREE_RATE,
) -> float | None:
    """Black-Scholes delta, using the volatility implied by the contract's own
    price when it has one (falls back to a flat 35%). T is in years."""
    if spot <= 0 or strike <= 0 or T <= 0:
        return None
    iv = _implied_vol(price, spot, strike, T, right, r) or _DEFAULT_IV
    try:
        d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
        delta = _norm_cdf(d1) if right == OptionRight.CALL else _norm_cdf(d1) - 1.0
        return round(delta, 4)
    except (ValueError, ZeroDivisionError):
        return None


def weekly_expiries(dates) -> set[date]:
    """Each calendar week's last expiration: the regular weekly (Friday, or
    Thursday in a holiday week), dropping the daily expirations that index
    ETFs list, so a chain doesn't balloon to every trading day.

    A range that ends midweek has no weekly in its last week, so a date only
    counts when no trading day follows it that week. If none qualifies, as in a
    same-day range, each week's last date is kept."""
    last_in_week: dict = {}
    for d in dates:
        week = d.isocalendar()[:2]
        if week not in last_in_week or d > last_in_week[week]:
            last_in_week[week] = d
    last = set(last_in_week.values())
    return {d for d in last if not _trades_later_that_week(d)} or last


def _trades_later_that_week(d: date) -> bool:
    return any(is_us_equity_trading_day(d + timedelta(days=i)) for i in range(1, 7 - d.weekday()))
