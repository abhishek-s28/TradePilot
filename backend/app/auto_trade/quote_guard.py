"""Pre-submit quote check for option entries.

Strategies pick contracts from a chain snapshot that can be seconds-to-minutes
old. Before an option order is sent we re-quote every leg and refuse to trade
on anything but a real, reasonably tight two-sided market. Single-leg buys are
re-priced from that live quote so the limit is a price someone is actually
showing, not a model estimate.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from app.models.domain import AssetClass, Side

# Buy limit = mid + this share of the half-spread: a touch more aggressive than
# mid so liquid contracts fill, without paying the full ask.
_MID_IMPROVEMENT = 0.25


@dataclass
class QuoteCheck:
    ok: bool
    proposal: Any
    reason: str = ""


def option_tick(price: float) -> float:
    """Standard penny-program increments: $0.01 under $3, $0.05 at/above $3."""
    return 0.01 if price < 3.0 else 0.05


def round_to_tick(price: float) -> float:
    tick = option_tick(price)
    return round(math.floor(price / tick + 1e-9) * tick, 2)


async def check_option_quotes(
    proposal: Any, provider: Any, max_spread_pct: float, min_price: float = 0.0
) -> QuoteCheck:
    if getattr(proposal, "asset_class", None) != AssetClass.OPTION:
        return QuoteCheck(True, proposal)
    legs = list(getattr(proposal, "legs", None) or [proposal.symbol])
    quotes = {}
    for leg in legs:
        try:
            q = await provider.get_option_quote(leg)
        except Exception as exc:  # noqa: BLE001
            return QuoteCheck(False, proposal, f"quote_unavailable:{leg}:{type(exc).__name__}")
        bid = float(getattr(q, "bid", 0.0) or 0.0)
        ask = float(getattr(q, "ask", 0.0) or 0.0)
        if bid <= 0 or ask <= 0 or ask < bid:
            return QuoteCheck(False, proposal, f"no_real_quote:{leg}")
        mid = (bid + ask) / 2
        spread_pct = (ask - bid) / mid
        if spread_pct > max_spread_pct:
            return QuoteCheck(
                False, proposal, f"spread_too_wide:{leg}:{spread_pct:.2f}>{max_spread_pct:.2f}"
            )
        quotes[leg] = (bid, ask, mid)

    if len(legs) != 1 or getattr(proposal, "side", Side.BUY) != Side.BUY:
        # Multi-leg / credit orders keep the strategy's net price; we only
        # required that every leg has a real, tight market.
        return QuoteCheck(True, proposal)

    bid, ask, mid = quotes[legs[0]]
    if mid < min_price:
        return QuoteCheck(False, proposal, f"option_too_cheap:{legs[0]}:{mid:.2f}<{min_price:.2f}")
    limit = mid + _MID_IMPROVEMENT * (ask - mid)
    limit = min(ask, max(bid, round_to_tick(limit)))
    qty = int(getattr(proposal, "qty", 1) or 1)
    cost = round(limit * 100 * qty, 2)
    values = dict(getattr(proposal, "signal_values", {}) or {})
    values.update(
        {
            "quote_bid": bid,
            "quote_ask": ask,
            "quote_spread_pct": round((ask - bid) / mid, 4),
            "strategy_limit_price": getattr(proposal, "limit_price", None),
        }
    )
    repriced = replace(
        proposal,
        limit_price=limit,
        est_cost_usd=cost,
        max_risk_usd=cost,
        option_premium_per_contract=round(limit * 100, 2),
        signal_values=values,
    )
    return QuoteCheck(True, repriced)
