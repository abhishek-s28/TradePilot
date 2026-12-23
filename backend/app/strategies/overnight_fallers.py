"""Buy the day's biggest falling stocks in the closing auction, sell at the next open.

At 3:45pm, out of every heavily traded US stock (delisted ones included in the
test): down 5% or more, in the bottom fifth of the day's range, ten at most,
deepest fall first. Market-on-close orders buy them and market-on-open orders
sell them the next trading day, so neither side pays the bid/ask spread.

Tested 2016-2026 on real 3:45pm prices, 2,703 days: +16 bp a night after 5 bp of
costs (t=3.1), +14 bp (t=2.4) on the 2,027 days not looked at while choosing it.
It is thin: at 12 bp of costs +9 bp (t=1.7), and with IBKR's $1 minimum
commission on $3,000 positions about $22 a day (t=1.8) with 5 losing years out
of 11. Crossing the spread on both sides would leave nothing, hence the
auctions. The worst night, 6 March 2020, lost 38%: all ten were oil stocks.
Paper account only, until real fills show that it works.

Nights when more than 30 stocks qualify are skipped: the whole market is falling
and all ten positions become one bet. Those nights earned about nothing ($0.60 a
day) and held most of the risk. Skipping them leaves the income where it was and
takes the worst night from -$11,700 to -$4,400 at the default size. It is a risk
limit, chosen on data already seen, not a second source of profit.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.market.session import is_us_equity_trading_day, minutes_to_close, regular_close_time
from app.models.domain import AssetClass, OrderType, Side
from app.risk.manager import OrderProposal
from app.strategies.alpaca_auto import BaseStrategy

log = get_logger(__name__)
NY = ZoneInfo("America/New_York")

NAME = "overnight_fallers"
SELL_AT_OPEN = "overnight_sell_at_open"         # market-on-open order, sent before the open
SELL_NOW = "overnight_missed_open"              # the open was missed: sell at the market

ENTRY_WINDOW = (15, 10.75)                      # minutes before the close; NYSE stops taking these orders at 10
PREPARE_FROM = 90                               # minutes before the close to start loading the stock list
MAX_NAMES = 10
MAX_QUALIFYING = 30                             # more than this is a market-wide fall: skip the night
MIN_DROP, MAX_RANGE_POSITION = 0.05, 0.20
MIN_PRICE, MIN_VOLUME, MIN_ATR = 5.0, 1_000_000, 0.50
_HISTORY_DAYS = 14                              # for average volume and ATR
_BAD_NIGHT_PCT = 0.05                           # one night in a hundred loses more; caps total size
_BAD_TRADE_PCT = 0.10                           # one trade in a hundred loses more; caps each position
_CONFIDENCE = 0.95                              # passes every floor; the test is the evidence, not this number
_NOT_A_STOCK = re.compile(
    r"\b(ETF|ETN|ETP|FUND|TRUST UNITS|INDEX|PROSHARES|ISHARES|DIREXION|SPDR|2X|3X|WARRANTS?|RIGHTS?|UNITS?|PREFERRED)\b",
    re.I,
)


@dataclass(frozen=True)
class Today:
    open: float
    high: float
    low: float
    price: float


class OvernightFallers(BaseStrategy):
    holds_overnight = True

    def __init__(self) -> None:
        self.name = NAME

    async def should_exit(self, position, account, market) -> bool:
        return await self.exit_reason(position, market) is not None

    async def exit_reason(self, position, market=None, now: datetime | None = None) -> str | None:
        local = (now or datetime.now(timezone.utc)).astimezone(NY)
        today = local.date()
        if not is_us_equity_trading_day(today) or today <= position.opened_at.astimezone(NY).date():
            return None
        if time(4, 0) <= local.time() < time(9, 25):
            return SELL_AT_OPEN
        # Leave the opening auction alone, then sell whatever it didn't.
        return SELL_NOW if time(9, 32) <= local.time() < regular_close_time(today) else None


def in_entry_window(now: datetime) -> bool:
    return _normal_day(now) and ENTRY_WINDOW[1] <= minutes_to_close(now) <= ENTRY_WINDOW[0]


def time_to_prepare(now: datetime) -> bool:
    return _normal_day(now) and ENTRY_WINDOW[1] <= minutes_to_close(now) <= PREPARE_FROM


def _normal_day(now: datetime) -> bool:
    day = now.astimezone(NY).date()                 # half days were not part of the test
    return is_us_equity_trading_day(day) and regular_close_time(day) == time(16, 0)


def pick(previous_close: dict[str, float], today: dict[str, Today]) -> list[tuple[float, str, Today]]:
    """(change, symbol, prices) of the stocks to buy, deepest fall first."""
    found = []
    for symbol, prev in previous_close.items():
        t = today.get(symbol)
        if t is None or t.price < MIN_PRICE or t.high <= t.low:
            continue
        if not 0.55 <= t.open / prev <= 1.9:        # probably a split: the two prices don't compare
            continue
        change = t.price / prev - 1
        if change <= -MIN_DROP and (t.price - t.low) / (t.high - t.low) < MAX_RANGE_POSITION:
            found.append((change, symbol, t))
    return sorted(found, key=lambda f: f[:2])


def position_size(max_trade_loss: float, max_daily_loss: float) -> float:
    return min(max_trade_loss / _BAD_TRADE_PCT, max_daily_loss / _BAD_NIGHT_PCT / MAX_NAMES)


async def faller_proposals(screen, config, *, blocked: set[str] = frozenset(), slots: int = MAX_NAMES,
                           now: datetime | None = None) -> list[OrderProposal]:
    """Market-on-close orders for today's biggest fallers."""
    now = now or datetime.now(timezone.utc)
    if not in_entry_window(now):
        return []
    previous_close = await screen.liquid_stocks(now)
    today = await screen.today(sorted(previous_close), now)
    if len(today) < 0.8 * len(previous_close):
        log.warning("fallers.market_data_incomplete", stocks=len(previous_close), prices=len(today))
        return []
    each = position_size(config.max_trade_loss_usd, config.max_daily_loss_usd)
    fallers = pick(previous_close, today)
    log.info("fallers.screened", stocks=len(today), fallers=len(fallers), names=[f[1] for f in fallers[:MAX_NAMES]])
    if len(fallers) > MAX_QUALIFYING:
        log.info("fallers.night_skipped", reason="market_wide_fall", fallers=len(fallers), limit=MAX_QUALIFYING)
        return []
    out: list[OrderProposal] = []
    for change, symbol, t in fallers[:MAX_NAMES]:   # a blocked name is skipped, not replaced
        qty = int(each // t.price)
        if symbol in blocked or qty < 1 or len(out) >= slots:
            continue
        cost = round(qty * t.price, 2)
        out.append(OrderProposal(
            strategy_name=NAME, legs=[], symbol=symbol, underlying=symbol, asset_class=AssetClass.STOCK,
            side=Side.BUY, qty=qty, order_type=OrderType.MARKET_ON_CLOSE, est_cost_usd=cost,
            max_risk_usd=round(cost * _BAD_TRADE_PCT, 2), confidence=_CONFIDENCE, reason=f"{NAME}_entry",
            signal_values={"change": round(change, 4), "price": t.price, "day_low": t.low, "day_high": t.high},
        ))
    return out


class AlpacaScreen:
    """The whole US stock market from Alpaca's free data: full-market prices 15
    minutes late for the day's range, live IEX trades for the current price."""

    def __init__(self, client=None) -> None:
        self._client = client
        self._stocks: tuple[date, dict[str, float]] | None = None

    def _data(self):
        if self._client is None:
            from app.data.alpaca_provider import AlpacaMarketDataProvider

            self._client = AlpacaMarketDataProvider()._stock_data
        return self._client

    async def liquid_stocks(self, now: datetime) -> dict[str, float]:
        """Yesterday's close of every heavily traded stock. Loaded once a day."""
        day = now.astimezone(NY).date()
        if self._stocks and self._stocks[0] == day:
            return self._stocks[1]
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        from app.universe.loader import load_universe

        symbols = sorted(
            r.symbol for r in await load_universe()
            if r.tradable and not r.etf and r.exchange in {"NYSE", "NASDAQ", "AMEX"}
            and re.fullmatch(r"[A-Z]{1,5}", r.symbol) and not _NOT_A_STOCK.search(r.name)
        )
        midnight = datetime.combine(day, time(0), tzinfo=NY)
        found: dict[str, float] = {}
        last_day: date | None = None
        history: dict[str, list] = {}
        for chunk in _chunks(symbols, 1000):
            resp = await asyncio.to_thread(self._data().get_stock_bars, StockBarsRequest(
                symbol_or_symbols=chunk, timeframe=TimeFrame.Day, start=midnight - timedelta(days=35),
                end=midnight - timedelta(seconds=1), feed=DataFeed.SIP,
            ))
            history.update({s: bars for s, bars in resp.data.items() if bars})
        if history:
            last_day = max(bars[-1].timestamp for bars in history.values()).astimezone(NY).date()
        for symbol, bars in history.items():
            if bars[-1].timestamp.astimezone(NY).date() == last_day and _is_liquid(bars):
                found[symbol] = float(bars[-1].close)
        log.info("fallers.stock_list", listed=len(symbols), liquid=len(found), last_day=str(last_day))
        if len(found) < 300 or last_day is None or (day - last_day).days > 5:
            raise RuntimeError(f"stock list looks wrong: {len(found)} liquid stocks up to {last_day}")
        self._stocks = (day, found)
        return found

    async def today(self, symbols: list[str], now: datetime) -> dict[str, Today]:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest

        day = now.astimezone(NY).date()
        out: dict[str, Today] = {}
        for chunk in _chunks(symbols, 1000):
            late, live = await asyncio.gather(*(
                asyncio.to_thread(self._data().get_stock_snapshot,
                                  StockSnapshotRequest(symbol_or_symbols=chunk, feed=feed))
                for feed in (DataFeed.DELAYED_SIP, DataFeed.IEX)
            ))
            for symbol in chunk:
                full = late.get(symbol)
                bar = full.daily_bar if full else None
                if bar is None or bar.timestamp.astimezone(NY).date() != day:
                    continue
                trades = [s.latest_trade for s in (full, live.get(symbol)) if s and s.latest_trade]
                if not trades:
                    continue
                price = float(max(trades, key=lambda t: t.timestamp).price)
                out[symbol] = Today(float(bar.open), max(float(bar.high), price), min(float(bar.low), price), price)
        return out


def _is_liquid(bars) -> bool:
    bars = bars[-(_HISTORY_DAYS + 1):]
    if len(bars) <= _HISTORY_DAYS or bars[-1].close < MIN_PRICE:
        return False
    if any(not 0.55 <= b.open / a.close <= 1.9 for a, b in zip(bars, bars[1:])):
        return False                                # recent split: volumes and ranges don't compare
    volume = sum(b.volume for b in bars[1:]) / _HISTORY_DAYS
    atr = sum(max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close))
              for a, b in zip(bars, bars[1:])) / _HISTORY_DAYS
    return volume >= MIN_VOLUME and atr >= MIN_ATR


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]
