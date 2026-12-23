"""Small accounts: buy an S&P 500 fund once and keep it.

Tested on every one-year window from 2006 to 2025 with $500, whole shares and $1
an order: the median year made $67 and 17% of years lost money. The ETF dips the
bot traded before lost $29 in the median year, and 70% of years lost money,
because about 78 orders a year cost more than the dips earned. A 200-day trend
filter, 12-month momentum and sector rotation all made less than holding, and a
2x fund with a trend filter was not reliably better (t=1.0).

This is the market's return, not an edge. The bot never sells, so the position
falls with the market: 51% at worst in the test, from 2007 to 2009.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.core.logging import get_logger
from app.market.session import closing_auction_open
from app.models.domain import AssetClass, OrderType, Side
from app.risk.manager import OrderProposal
from app.strategies.alpaca_auto import BaseStrategy
from app.strategies.swing_dip import _MAX_SPREAD_PCT, in_entry_window

log = get_logger(__name__)

NAME = "index_hold"
SYMBOL = "SPYM"                                 # S&P 500 fund under $100 a share, so $500 buys several
_INVEST_PCT = 0.98                              # leaves something for the commission


class IndexHold(BaseStrategy):
    """Never sells: no stop-loss and no end-of-day exit."""

    holds_overnight = True

    def __init__(self) -> None:
        self.name = NAME

    async def should_exit(self, position, account, market) -> bool:
        return False

    async def exit_reason(self, position, market, now: datetime | None = None) -> str | None:
        return None


async def index_proposals(market, account, positions, config, *, disabled: set[str] = frozenset(),
                          blocked: set[str] = frozenset(), auctions: bool = False,
                          now: datetime | None = None) -> list[OrderProposal]:
    """One buy near the close, once every other share position is sold.

    There is no stop-loss, so the whole cost counts as the trade's risk and has to
    fit the per-trade loss limit."""
    now = now or datetime.now(timezone.utc)
    if NAME in disabled or SYMBOL in blocked or not in_entry_window(now):
        return []
    shares = [p.symbol for p in positions if p.asset_class == AssetClass.STOCK]
    if shares:
        if SYMBOL not in shares:
            log.info("index_hold.waiting", for_sale_of=shares)
        return []
    quote = (await market.get_quotes([SYMBOL])).get(SYMBOL)
    if quote is None or quote.bid <= 0 or quote.ask < quote.bid or (
        (quote.ask - quote.bid) / quote.ask > _MAX_SPREAD_PCT
    ):
        log.info("index_hold.quote_not_ready", bid=quote and quote.bid, ask=quote and quote.ask)
        return []                                   # try again next scan
    limit = round(quote.ask * 1.0005, 2)
    qty = int(min(account.equity * _INVEST_PCT, config.max_trade_loss_usd) // limit)
    if qty < 1:
        return []
    cost = round(qty * limit, 2)
    at_close = auctions and closing_auction_open(now)
    return [OrderProposal(
        strategy_name=NAME, legs=[], symbol=SYMBOL, underlying=SYMBOL, asset_class=AssetClass.STOCK,
        side=Side.BUY, qty=qty, est_cost_usd=cost, max_risk_usd=cost,
        limit_price=None if at_close else limit, order_type=OrderType.MARKET_ON_CLOSE if at_close else None,
        confidence=0.75, reason="index_hold_entry",
        signal_values={"quote_bid": quote.bid, "quote_ask": quote.ask},
    )]
