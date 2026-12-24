"""Day trading the S&P 500 and Nasdaq 100 when they leave their normal range.

The rule is from Zarattini, Aziz and Barbon, "Beat the Market" (2024), with its
published settings. For each half hour from 10:00 to 15:30 the normal range is
the average move from the open at that time of day over the last 14 full days,
around today's open and yesterday's close. Above it: buy. Below it: sell short.
A position is closed when price falls back inside the range or through the day's
average price (VWAP), at a 2% loss, or 10 minutes before the close.

Tested on 2,743 days, 2016-2026, with $25,000 in each fund, 1.5 cents a share of
costs a side, a 2% stop and everything sold at 3:50pm: $13.60 a day (t=3.3), 4 of
11 years lost money, 1-in-100 day -$478, worst day -$1,563. After the paper's own
data ended it made $15.30 a day (t=1.8).

This is a trial, not a proven strategy. The rule lost money on IWM. On 11 other
ETFs it made 1.3 bp a day before costs (t=2.2, 8 of 11 positive), but their costs
ate it. So it runs on the IBKR paper account only. That account fills orders at
prices up to 15 minutes old, which flatters a rule that follows moves, so every
trade also records live prices. Judge the trial on `live_pnl_usd`.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.market.session import is_us_equity_trading_day, regular_close_time
from app.models.domain import AssetClass, OrderType, Side
from app.risk.manager import OrderProposal
from app.strategies.alpaca_auto import BaseStrategy
from app.strategies.swing_dip import NY

NAME = "intraday_trend"
# Signals come from the first fund, orders go to the second. It tracks the same
# index, and the ETF dip strategy may already hold SPY or QQQ.
FUNDS = {"SPY": "IVV", "QQQ": "QQQM"}
STOP_LOSS_PCT = 0.02
_POSITION_PCT = 0.05                            # of equity, before the dollar limit
_DAYS = 14
_HALF_HOURS = 13                                # in a full trading day
_FIRST, _LAST = time(10, 0), time(15, 30)
_ON_TIME = timedelta(minutes=4)                 # later than this, wait for the next half hour
_MAX_SPREAD_PCT = 0.001
_FILL_COST = 0.01                               # dollars a share, on top of commissions
_CONFIDENCE = 0.75


@dataclass(frozen=True)
class Range:
    upper: float
    lower: float
    vwap: float


def due(now: datetime) -> datetime | None:
    """The half hour to act on now, if there is one. Half days are left out, as in the test."""
    local = now.astimezone(NY)
    if not is_us_equity_trading_day(local.date()) or regular_close_time(local.date()) != time(16, 0):
        return None
    mark = local.replace(minute=local.minute // 30 * 30, second=0, microsecond=0)
    return mark if _FIRST <= mark.time() <= _LAST and local - mark <= _ON_TIME else None


def target(held: int, price: float, r: Range) -> int:
    """1 to be long, -1 to be short, 0 to be out."""
    if price > r.upper:
        return 1
    if price < r.lower:
        return -1
    if held > 0 and price < max(r.upper, r.vwap) or held < 0 and price > min(r.lower, r.vwap):
        return 0
    return held


def normal_range(history: list, today_open: float, vwap: float, mark: datetime) -> Range | None:
    """`history`: half-hour bars of earlier days. None without 14 full days and yesterday."""
    days: dict[date, list] = {}
    for b in history:
        at = b.timestamp.astimezone(NY)
        if time(9, 30) <= at.time() < time(16, 0):
            days.setdefault(at.date(), []).append(b)
    today = mark.astimezone(NY).date()
    days = {d: sorted(bars, key=lambda b: b.timestamp) for d, bars in days.items() if d < today}
    full = sorted(d for d, bars in days.items() if len(bars) == _HALF_HOURS)[-_DAYS:]
    if len(full) < _DAYS or (today - max(days)).days > 5 or today_open <= 0 or vwap <= 0:
        return None
    local = mark.astimezone(NY)
    slot = ((local.hour * 60 + local.minute) - 570) // 30 - 1      # the bar that ends at the mark
    move = sum(abs(float(days[d][slot].close) / float(days[d][0].open) - 1) for d in full) / _DAYS
    yesterday = float(days[max(days)][-1].close)
    return Range(max(today_open, yesterday) * (1 + move), min(today_open, yesterday) * (1 - move), vwap)


def price_of(quote) -> float | None:
    """The middle of a tight quote."""
    if quote is None or quote.bid <= 0 or quote.ask < quote.bid:
        return None
    return (quote.bid + quote.ask) / 2 if (quote.ask - quote.bid) / quote.ask <= _MAX_SPREAD_PCT else None


def _live_fill(quote, side: int) -> float:
    """A fair fill for the record. IEX quotes are wider than the market, so use their
    middle and the cent of cost from the test."""
    return round(price_of(quote) + side * _FILL_COST, 4)


def entry(fund: str, side: int, quote, equity: float, max_trade_loss: float, r: Range, signal: float) -> OrderProposal | None:
    price = quote.ask if side > 0 else quote.bid
    qty = int(min(equity * _POSITION_PCT, max_trade_loss / STOP_LOSS_PCT) // price)
    if qty < 1:
        return None
    cost = round(qty * price, 2)
    return OrderProposal(
        strategy_name=NAME, legs=[], symbol=fund, underlying=fund, asset_class=AssetClass.STOCK,
        side=Side.BUY if side > 0 else Side.SELL, qty=qty, est_cost_usd=cost, order_type=OrderType.MARKET,
        max_risk_usd=round(cost * STOP_LOSS_PCT, 2), confidence=_CONFIDENCE, reason=f"{NAME}_entry",
        signal_values={"live_price": _live_fill(quote, side), "signal_price": signal, "upper": round(r.upper, 2),
                       "lower": round(r.lower, 2), "vwap": round(r.vwap, 2)},
    )


class IntradayTrend(BaseStrategy):
    """Watches the 2% stop on live prices. The end-of-day exit does the rest."""

    def __init__(self) -> None:
        self.name = NAME

    async def should_exit(self, position, account, market) -> bool:
        price = price_of((await market.get_quotes([position.symbol])).get(position.symbol))
        if price is None or position.avg_price <= 0:
            return False
        change = price / position.avg_price - 1
        return (change if position.qty > 0 else -change) <= -STOP_LOSS_PCT


async def live_result(position, order_row, market) -> dict:
    """What the trade would have made at live prices, after $2 or more in commissions."""
    opened = ((order_row.payload or {}).get("signal_values") or {}).get("live_price") if order_row else None
    quote = (await market.get_quotes([position.symbol])).get(position.symbol)
    if not opened or price_of(quote) is None:
        return {}
    price = _live_fill(quote, -1 if position.qty > 0 else 1)
    commission = 2 * max(1.0, 0.005 * abs(position.qty))
    return {"live_entry": opened, "live_exit": price,
            "live_pnl_usd": round((price - opened) * position.qty - commission, 2)}


class AlpacaRange:
    """The normal range from Alpaca's free data: full-market history, and today's
    average price from live IEX trades."""

    def __init__(self, client=None) -> None:
        self._client = client
        self._history: dict[str, tuple[date, list, float]] = {}

    def _data(self):
        if self._client is None:
            from app.data.alpaca_provider import AlpacaMarketDataProvider

            self._client = AlpacaMarketDataProvider()._stock_data
        return self._client

    async def _bars(self, symbol: str, minutes: int, start: datetime, end: datetime, feed: str) -> list:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        resp = await asyncio.to_thread(self._data().get_stock_bars, StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame(minutes, TimeFrameUnit.Minute), start=start, end=end,
            feed=DataFeed(feed),
        ))
        return list(resp.data.get(symbol, []))

    async def range_for(self, symbol: str, mark: datetime) -> Range | None:
        local = mark.astimezone(NY)
        opening = local.replace(hour=9, minute=30)
        known = self._history.get(symbol)
        if known is None or known[0] != local.date():
            midnight = local.replace(hour=0, minute=0)
            history, first = await asyncio.gather(
                self._bars(symbol, 30, midnight - timedelta(days=35), midnight - timedelta(seconds=1), "sip"),
                self._bars(symbol, 1, opening, opening + timedelta(seconds=59), "sip"),
            )
            if not history or not first:
                return None
            known = (local.date(), history, float(first[0].open))
            self._history[symbol] = known
        today = await self._bars(symbol, 1, opening, mark - timedelta(seconds=1), "iex")
        volume = sum(float(b.volume) for b in today)
        vwap = sum(float(b.vwap) * float(b.volume) for b in today) / volume if volume else 0.0
        return normal_range(known[1], known[2], vwap, mark)
