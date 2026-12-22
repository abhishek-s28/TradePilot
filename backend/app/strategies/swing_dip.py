"""Buy short-term dips in US stock ETFs with shares and sell the bounce.

Signals come from finished daily bars and trade the next morning, so positions
are held overnight, usually for a few days. Shares are used because an ETF's
bid/ask spread is a few hundredths of a percent; the same idea through options
loses its edge to costs.

Tested on 14 ETFs from 2006 to 2026 (next-open fills, 5 bp round trip). Every
rule made money after costs. With the stop and size limits below, the edge over
simply holding the same amount of SPY is small and not statistically certain.
It did not show up in bonds, gold or emerging markets, so keep the universe as
it is. The rules overlap a lot: most of them buy the same dips.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.logging import get_logger
from app.models.domain import AssetClass, Side
from app.risk.manager import OrderProposal
from app.strategies.alpaca_auto import BaseStrategy

log = get_logger(__name__)
NY = ZoneInfo("America/New_York")

UNIVERSE = ("SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLU", "XLY", "SMH", "EFA")
ENTRY_WINDOW = (time(9, 30), time(10, 30))      # the test buys at the open; later is a different trade
STOP_LOSS_PCT = 0.08
POSITION_PCT = 0.05                             # of equity, before the dollar limits below
_BAD_DAY_PCT = 0.03                             # a bad day for the whole basket; caps total size
_MAX_SPREAD_PCT = 0.002
_MIN_BARS = 210
_CONFIDENCE = 0.75


@dataclass(frozen=True)
class Rule:
    enter: Callable[[pd.DataFrame], pd.Series]
    exit: Callable[[pd.DataFrame], pd.Series]


def _ibs(d):
    return (d["close"] - d["low"]) / (d["high"] - d["low"]).where(lambda x: x > 0)


def _williams(d, n=5):
    hi, lo = d["high"].rolling(n).max(), d["low"].rolling(n).min()
    return (hi - d["close"]) / (hi - lo).where(lambda x: x > 0)


def _sma(d, n):
    return d["close"].rolling(n).mean()


def _uptrend(d):
    return d["close"] > _sma(d, 200)


def _above_prior_high(d):
    return d["close"] > d["high"].shift()


def _rsi2(d):
    diff = d["close"].diff()
    up = diff.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    down = (-diff.clip(upper=0)).ewm(alpha=0.5, adjust=False).mean()
    return 100 - 100 / (1 + up / down)


def _three_down(d):
    fell = d["close"] < d["close"].shift()
    return fell & fell.shift(1, fill_value=False) & fell.shift(2, fill_value=False)


RULES: dict[str, Rule] = {
    # Closed in the bottom fifth of the day's range; sell above the prior high.
    "ibs_reversal": Rule(lambda d: _ibs(d) < 0.2, _above_prior_high),
    # Near the 5-day low in an uptrend; sell once back in the top 30%.
    "williams_dip": Rule(lambda d: (_williams(d) > 0.9) & _uptrend(d), lambda d: _williams(d) < 0.3),
    "three_down_days": Rule(lambda d: _three_down(d) & _uptrend(d), _above_prior_high),
    "bollinger_dip": Rule(
        lambda d: (d["close"] < _sma(d, 20) - 2 * d["close"].rolling(20).std()) & _uptrend(d),
        lambda d: d["close"] > _sma(d, 20),
    ),
    "rsi2_dip": Rule(lambda d: (_rsi2(d) < 10) & _uptrend(d), lambda d: d["close"] > _sma(d, 5)),
}


def signals(daily: pd.DataFrame, name: str) -> tuple[pd.Series, pd.Series]:
    """(enter, exit) for each finished daily bar. Never both on the same bar."""
    rule = RULES[name]
    leave = rule.exit(daily).fillna(False).astype(bool)
    return rule.enter(daily).fillna(False).astype(bool) & ~leave, leave


class SwingDip(BaseStrategy):
    """One rule. Its position ignores the end-of-day exit and is sold by `exit_reason`."""

    def __init__(self, name: str) -> None:
        self.name = name

    async def should_exit(self, position, account, market) -> bool:
        return await self.exit_reason(position, market) is not None

    async def exit_reason(self, position, market, now: datetime | None = None) -> str | None:
        now = now or datetime.now(timezone.utc)
        local = now.astimezone(NY)
        if local.weekday() >= 5 or not time(9, 30) <= local.time() < time(16, 0):
            return None
        cost = abs(position.avg_price * position.qty)
        if cost > 0 and position.unrealized_pnl / cost <= -STOP_LOSS_PCT:
            return "swing_stop_loss"
        daily = await finished_daily_bars(market, position.symbol, now)
        if daily is None or daily.index[-1] < position.opened_at.astimezone(NY).date():
            return None                             # no finished day since we bought
        _, leave = signals(daily, self.name)
        return f"{self.name}_bounce" if leave.iloc[-1] else None


SWING_REGISTRY: dict[str, SwingDip] = {name: SwingDip(name) for name in RULES}
_BARS: dict[str, tuple[date, pd.DataFrame]] = {}


async def finished_daily_bars(market, symbol: str, now: datetime) -> pd.DataFrame | None:
    """Daily bars up to the previous session, fetched once per symbol per day."""
    today = now.astimezone(NY).date()
    if symbol in _BARS and _BARS[symbol][0] == today:
        return _BARS[symbol][1]
    bars = await market.get_bars(symbol, "1Day", now - timedelta(days=420), now)
    d = pd.DataFrame(
        [(b.timestamp.astimezone(NY).date() if b.timestamp.hour else b.timestamp.date(),
          b.open, b.high, b.low, b.close) for b in bars],
        columns=["day", "open", "high", "low", "close"],
    ).drop_duplicates("day", keep="last").set_index("day").sort_index()
    d = d[d.index < today]
    if len(d) < _MIN_BARS or (today - d.index[-1]).days > 5:
        log.warning("swing.bars_unusable", symbol=symbol, bars=len(d))
        return None
    d = _undo_splits(d)
    if d["close"].pct_change().abs().max() > 0.25:   # not a split we recognize: don't trust it
        log.warning("swing.price_jump_skipped", symbol=symbol)
        return None
    _BARS[symbol] = (today, d)
    return d


def _undo_splits(d: pd.DataFrame) -> pd.DataFrame:
    """The feed's prices are unadjusted; divide everything before an N-for-1 split by N."""
    d = d.astype(float)
    ratio = d["close"].shift() / d["open"]
    for day in d.index[ratio > 1.8]:
        n = round(ratio[day])
        if abs(ratio[day] / n - 1) < 0.08:
            d.loc[d.index < day] /= n
    return d


def in_entry_window(now: datetime) -> bool:
    return ENTRY_WINDOW[0] <= now.astimezone(NY).time() < ENTRY_WINDOW[1]


def position_budget(equity: float, max_trade_loss: float) -> float:
    """Dollars per position: 5% of equity, but a stop-out may not exceed the per-trade loss limit."""
    return min(equity * POSITION_PCT, max_trade_loss / STOP_LOSS_PCT)


def total_budget(equity: float, max_daily_loss: float) -> float:
    """Dollars across all swing positions: a 3% drop in the basket may not exceed the daily loss limit."""
    return min(equity * 0.5, max_daily_loss / _BAD_DAY_PCT)


async def swing_proposals(market, account, positions, config, *, disabled: set[str] = frozenset(),
                          blocked: set[str] = frozenset(), now: datetime | None = None) -> list[OrderProposal]:
    """Share orders for this morning, deepest dips first, within the size limits."""
    now = now or datetime.now(timezone.utc)
    names = [n for n in RULES if n not in disabled]
    if not names or not in_entry_window(now):
        return []
    held = {p.symbol for p in positions}
    used = sum(abs(p.qty * p.current_price) for p in positions
               if p.asset_class == AssetClass.STOCK and p.symbol in UNIVERSE)
    room = total_budget(account.equity, config.max_daily_loss_usd) - used
    each = position_budget(account.equity, config.max_trade_loss_usd)
    found = []
    for symbol in UNIVERSE:
        if symbol in held or symbol in blocked:
            continue
        daily = await finished_daily_bars(market, symbol, now)
        if daily is None:
            continue
        name = next((n for n in names if signals(daily, n)[0].iloc[-1]), None)
        if name:
            found.append((float(_ibs(daily).iloc[-1]), symbol, name))
    out: list[OrderProposal] = []
    for ibs, symbol, name in sorted(found):
        quote = await market.get_quote(symbol)
        if quote.bid <= 0 or quote.ask < quote.bid or (quote.ask - quote.bid) / quote.ask > _MAX_SPREAD_PCT:
            log.info("swing.quote_not_ready", symbol=symbol, bid=quote.bid, ask=quote.ask)
            continue                                # try again next scan
        limit = round(quote.ask * 1.0005, 2)
        qty = int(min(each, room) // limit)
        if qty < 1 or room < each / 2:              # no token-sized leftovers
            continue
        cost = round(qty * limit, 2)
        room -= cost
        out.append(OrderProposal(
            strategy_name=name, legs=[], symbol=symbol, underlying=symbol, asset_class=AssetClass.STOCK,
            side=Side.BUY, qty=qty, limit_price=limit, est_cost_usd=cost,
            max_risk_usd=round(cost * STOP_LOSS_PCT, 2), confidence=_CONFIDENCE, reason=f"{name}_entry",
            signal_values={"ibs": round(ibs, 3), "quote_bid": quote.bid, "quote_ask": quote.ask},
        ))
    return out
