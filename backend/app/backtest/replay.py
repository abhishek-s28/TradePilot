"""Replay backtest: runs the bot's real strategy and exit code on past bars.

For each completed 5-minute bar the strategies' own `scan()` runs with the
clock frozen at that moment and only the bars/news that existed then. Entries
happen at the NEXT bar's open, exits come from the live `evaluate_option_exit`
policy, and every trade pays a bid/ask spread plus commission.

What is modeled rather than observed: option prices. They are Black-Scholes
values at a constant volatility (recent realized volatility x 1.15), so implied
volatility changes are not captured and limit orders are assumed to fill. Read
results as "does this signal have an edge at all", not as a profit forecast.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from app.data.option_math import _bs_price, _estimate_delta, _years_to_expiry
from app.models.domain import AssetClass, NewsItem, OptionRight

NY = ZoneInfo("America/New_York")
BAR = timedelta(minutes=5)
COMMISSION_ROUND_TRIP = 1.75      # IBKR paper fills: ~$0.75 to buy, ~$1.00 to sell
_ENTRY_SPREAD_FRACTION = 0.25     # quote guard buys at mid + 25% of the half-spread


@dataclass(frozen=True)
class Signal:
    symbol: str
    strategy: str
    at: datetime                  # decision time: when the signal bar completed
    direction: int                # +1 call, -1 put
    confidence: float
    strike: float
    expiration: datetime
    delta: float
    iv: float


@dataclass(frozen=True)
class Trade:
    signal: Signal
    entry_at: datetime
    exit_at: datetime
    reason: str
    entry_mid: float
    exit_mid: float
    pnl: float                    # USD per contract after spread and commission
    gross: float                  # USD per contract at mid prices, no costs
    cost_basis: float


@dataclass(frozen=True)
class _Contract:
    symbol: str
    strike: float
    right: OptionRight
    expiration: datetime
    mid: float
    delta: float
    bid: float
    ask: float
    spread_pct: float = 0.04
    liquidity_score: float = 1.0
    implied_volatility: float | None = None


def _strike_step(spot: float) -> float:
    return 1.0 if spot < 200 else 2.5 if spot < 500 else 5.0


def _occ(symbol: str, exp: date, right: OptionRight, strike: float) -> str:
    cp = "C" if right == OptionRight.CALL else "P"
    return f"{symbol}{exp:%y%m%d}{cp}{int(round(strike * 1000)):08d}"


class ReplayMarket:
    """Market data provider that only knows what had happened by `self.now`."""

    supplies_implied_volatility = False

    def __init__(self, symbol: str, bars5: pd.DataFrame, daily: pd.DataFrame,
                 news: dict[str, list[NewsItem]] | None = None) -> None:
        self.symbol = symbol
        self.bars5 = bars5
        self.starts = bars5.index.to_numpy()
        self.close = bars5["close"].to_numpy(float)
        self.daily_dates = np.array([t.date() for t in daily.index])
        self.daily_close = daily["close"].to_numpy(float)
        self.news = news or {}
        self.news_times = {k: [n.created_at for n in v] for k, v in self.news.items()}
        self.now: datetime = datetime.now(timezone.utc)
        self.pos = 0                       # number of completed bars
        self._chain: tuple[Any, list[_Contract]] | None = None
        self._iv: dict[date, float] = {}

    def seek(self, pos: int) -> None:
        self.pos = pos
        self.now = (self.bars5.index[pos - 1] + BAR).to_pydatetime()
        self._chain = None

    def frame(self) -> pd.DataFrame:
        """What the live bot fetches: the newest 500 bars of the last 20 days."""
        return self.bars5.iloc[max(0, self.pos - 500): self.pos]

    def iv(self) -> float:
        day = self.now.astimezone(NY).date()
        if day not in self._iv:
            i = int(np.searchsorted(self.daily_dates, day))   # days strictly before today
            closes = self.daily_close[max(0, i - 21): i]
            vol = float(np.std(np.diff(np.log(closes)))) * math.sqrt(252) if len(closes) > 10 else 0.30
            self._iv[day] = min(1.5, max(0.08, vol * 1.15))
        return self._iv[day]

    async def get_bars(self, symbol, timeframe, start, end, **_):
        day = self.now.astimezone(NY).date()
        i = int(np.searchsorted(self.daily_dates, day))
        closes = list(self.daily_close[max(0, i - 83): i]) + [self.close[self.pos - 1]]
        return [SimpleNamespace(close=c) for c in closes]

    async def get_news(self, symbols=None, *, lookback_hours=6.0, limit=20):
        from bisect import bisect_right

        since, out = self.now - timedelta(hours=lookback_hours), {}
        for s in symbols or []:
            times = self.news_times.get(s, [])
            for n in self.news.get(s, [])[bisect_right(times, since): bisect_right(times, self.now)]:
                out[n.id] = n
        return sorted(out.values(), key=lambda n: n.created_at, reverse=True)[:limit]

    async def get_options_chain(self, underlying, expiration=None, *_, min_dte=None, max_dte=None):
        key = (self.pos, min_dte, max_dte)
        if self._chain and self._chain[0] == key:
            return self._chain[1]
        spot, iv, today = self.close[self.pos - 1], self.iv(), self.now.astimezone(NY).date()
        step = _strike_step(spot)
        base, reach = round(spot / step) * step, int(spot * 0.15 / step) + 1
        out: list[_Contract] = []
        for d in range(min_dte or 0, (46 if max_dte is None else max_dte) + 1):
            exp = today + timedelta(days=d)
            if exp.weekday() != 4:
                continue
            expiry = datetime.combine(exp, dtime(), tzinfo=timezone.utc)
            T = _years_to_expiry(expiry, self.now)
            for k in range(-reach, reach + 1):
                strike = base + k * step
                for right in (OptionRight.CALL, OptionRight.PUT):
                    price = _bs_price(spot, strike, T, right, iv)
                    if price < 0.05:
                        continue
                    d1 = (math.log(spot / strike) + (0.04 + iv * iv / 2) * T) / (iv * math.sqrt(T))
                    nd1 = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
                    out.append(_Contract(_occ(underlying, exp, right, strike), strike, right, expiry, price,
                                         nd1 if right == OptionRight.CALL else nd1 - 1, price * .98, price * 1.02))
        self._chain = (key, out)
        return out


def _frozen_datetime(market: ReplayMarket):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return market.now.astimezone(tz) if tz else market.now.replace(tzinfo=None)

    return Frozen


def generate_signals(market: ReplayMarket, strategies: dict[str, Any], *, every: int = 1,
                     offset: int = 0) -> list[Signal]:
    """Run each strategy's scan() on every `every`-th completed regular-hours bar."""
    from app.strategies import alpaca_auto as aa

    saved = (aa.datetime, aa.time, aa._fetch_bars, aa._BARS_TTL_SECONDS, aa.zone_context)
    aa._DAILY_TREND_CACHE.clear()

    async def fetch(_market, _symbol):
        return market.frame()

    zones: dict[int, dict] = {}

    def zone_context(_df):             # same bars for every strategy in a step
        if market.pos not in zones:
            zones.clear()
            zones[market.pos] = saved[4](_df)
        return dict(zones[market.pos])

    aa.zone_context = zone_context
    aa.datetime = _frozen_datetime(market)
    aa.time = SimpleNamespace(monotonic=lambda: market.now.timestamp())
    aa._fetch_bars = fetch
    aa._BARS_TTL_SECONDS = 1.0
    account = SimpleNamespace(equity=100_000.0, buying_power=100_000.0, positions=[])
    out: list[Signal] = []

    async def run() -> None:
        local = market.bars5.index.tz_convert(NY)
        minutes = local.hour * 60 + local.minute
        usable = np.flatnonzero((minutes >= 570) & (minutes <= 935)) + 1    # bars starting 9:30-15:35
        for pos in usable[offset::every]:
            if pos < 200:
                continue
            market.seek(int(pos))
            for name, strat in strategies.items():
                for p in await strat.scan(market.symbol, account, market):
                    c = next((c for c in (market._chain or (None, []))[1] if c.symbol == p.symbol), None)
                    if c is None:
                        continue        # multi-leg structures are out of scope
                    out.append(Signal(market.symbol, name, market.now, 1 if c.right == OptionRight.CALL else -1,
                                      p.confidence, c.strike, c.expiration, c.delta, market.iv()))

    try:
        asyncio.run(run())
    finally:
        aa.datetime, aa.time, aa._fetch_bars, aa._BARS_TTL_SECONDS, aa.zone_context = saved
        aa._DAILY_TREND_CACHE.clear()
    return out


@dataclass
class ExitPolicy:
    """`decide(position, opened_at, peak, now)` → object with should_exit/reason/peak_pnl_pct."""
    decide: Callable[..., Any] | None = None
    name: str = field(default="live")

    def __call__(self, position, opened_at, peak, now):
        if self.decide:
            return self.decide(position, opened_at, peak, now)
        from app.auto_trade.option_exit import evaluate_option_exit

        return evaluate_option_exit(position, opened_at=opened_at, previous_peak_pnl_pct=peak, now=now)


def simulate(sig: Signal, bars5: pd.DataFrame, spread_pct: float, policy: ExitPolicy | None = None,
             max_days: int = 1) -> Trade | None:
    """Buy at the bar after the signal, then follow the exit policy bar by bar."""
    policy = policy or ExitPolicy()
    right = OptionRight.CALL if sig.direction > 0 else OptionRight.PUT
    i = int(bars5.index.searchsorted(pd.Timestamp(sig.at)))
    if i >= len(bars5) or bars5.index[i] - sig.at > timedelta(minutes=20):
        return None
    entry_at = bars5.index[i].to_pydatetime()

    def value(spot: float, at: datetime) -> float:
        return max(0.01, _bs_price(spot, sig.strike, _years_to_expiry(sig.expiration, at), right, sig.iv))

    entry_mid = value(float(bars5["open"].iloc[i]), entry_at)
    half = max(0.005, entry_mid * spread_pct / 2)
    paid = entry_mid + half * _ENTRY_SPREAD_FRACTION
    symbol = _occ(sig.symbol, sig.expiration.date(), right, sig.strike)
    last_day = entry_at.astimezone(NY).date() + timedelta(days=max_days - 1)
    closes, index = bars5["close"].to_numpy(float), bars5.index
    peak, mid, now, reason = None, entry_mid, entry_at, "data_end"
    for j in range(i, len(bars5)):
        now = index[j].to_pydatetime() + BAR
        local = now.astimezone(NY)
        if local.date() > last_day:
            reason = "day_end"
            break
        if not dtime(9, 30) <= local.time() <= dtime(16, 0):
            continue
        mid = value(closes[j], now)
        pos = SimpleNamespace(symbol=symbol, asset_class=AssetClass.OPTION, qty=1, avg_price=paid,
                              current_price=mid, market_value=mid * 100, unrealized_pnl=(mid - paid) * 100)
        d = policy(pos, entry_at, peak, now)
        peak = d.peak_pnl_pct
        if d.should_exit:
            reason = d.reason
            break
    got = max(0.0, mid - max(0.005, mid * spread_pct / 2))
    return Trade(sig, entry_at, now, reason, entry_mid, mid,
                 (got - paid) * 100 - COMMISSION_ROUND_TRIP, (mid - entry_mid) * 100, paid * 100)


def non_overlapping(signals: list[Signal], run: Callable[[Signal], Trade | None]) -> list[Trade]:
    """One open trade per symbol and strategy at a time, like the live bot."""
    busy: dict[tuple[str, str], datetime] = {}
    out: list[Trade] = []
    for s in sorted(signals, key=lambda s: s.at):
        key = (s.symbol, s.strategy)
        if s.at < busy.get(key, s.at):
            continue
        t = run(s)
        if t is not None:
            busy[key] = t.exit_at
            out.append(t)
    return out


def summarize(trades: list[Trade]) -> dict[str, float]:
    """Return on cost, with a t-stat clustered by day: trades on the same day
    ride the same market move, so days, not trades, are the sample size."""
    if not trades:
        return {"n": 0}
    pnl = np.array([t.pnl for t in trades])
    ret = np.array([t.pnl / t.cost_basis for t in trades])
    gross = np.array([t.gross / t.cost_basis for t in trades])
    days = pd.Series([t.entry_at.astimezone(NY).date() for t in trades])

    def tstat(x: np.ndarray) -> float:
        dev = pd.Series(x - x.mean()).groupby(days).sum()
        se = math.sqrt(float((dev ** 2).sum())) / len(x)
        return float(x.mean() / se) if se > 0 else 0.0

    losses = -pnl[pnl <= 0].sum()
    return {
        "n": len(trades), "days": int(days.nunique()), "win": float((pnl > 0).mean()),
        "avg_pnl": float(pnl.mean()), "ret": float(ret.mean()), "t": tstat(ret),
        "gross_ret": float(gross.mean()), "gross_t": tstat(gross),
        "pf": float(pnl[pnl > 0].sum() / losses) if losses > 0 else float("inf"),
    }
