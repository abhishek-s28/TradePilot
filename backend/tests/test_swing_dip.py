"""ETF dip strategies: signals, size limits, overnight holding, and the loop around them."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from app.auto_trade import loop as loop_module
from app.brokers.base import BrokerOrder
from app.models.domain import AssetClass, Bar, OrderStatus, Position, Quote
from app.risk.manager import RiskConfig
from app.strategies import swing_dip as sd

NY = sd.NY
TODAY = date(2026, 9, 16)                                         # a Wednesday
MORNING = datetime(2026, 9, 16, 9, 35, tzinfo=NY)


def _days(n=260, last=TODAY - timedelta(days=1)):
    return [d.date() for d in pd.bdate_range(end=last, periods=n)]


def _daily(ibs=0.5, **last):
    """A steady uptrend whose final bar closes at the given point of its range."""
    close = [100 + i * 0.1 for i in range(260)]
    d = pd.DataFrame({"open": close, "high": [c + 1 for c in close], "low": [c - 1 for c in close], "close": close},
                     index=_days())
    d.iloc[-1, d.columns.get_loc("low")] = close[-1] - 2 * ibs
    d.iloc[-1, d.columns.get_loc("high")] = close[-1] + 2 * (1 - ibs)
    for k, v in last.items():
        d.iloc[-1, d.columns.get_loc(k)] = v
    return d


class _Market:
    def __init__(self, frames, quote=(100.0, 100.02)):
        self.frames, self.quote, self.calls = frames, quote, 0

    async def get_bars(self, symbol, timeframe, start, end, **_):
        assert timeframe == "1Day"
        self.calls += 1
        d = self.frames.get(symbol, _daily())
        bars = [Bar(symbol=symbol, timestamp=datetime(i.year, i.month, i.day, 4, tzinfo=timezone.utc),
                    open=r.open, high=r.high, low=r.low, close=r.close, volume=1) for i, r in d.iterrows()]
        partial = bars[-1].model_copy(update={"timestamp": datetime(2026, 9, 16, 4, tzinfo=timezone.utc), "close": 1.0})
        return bars + [partial]                                   # today's unfinished bar must be ignored

    async def get_quote(self, symbol):
        return Quote(symbol=symbol, bid=self.quote[0], ask=self.quote[1], last=self.quote[0], bid_size=1,
                     ask_size=1, timestamp=MORNING)


@pytest.fixture(autouse=True)
def _fresh_cache():
    sd._BARS.clear()
    yield
    sd._BARS.clear()


ACCOUNT = SimpleNamespace(equity=700_000.0, buying_power=700_000.0)
LIMITS = RiskConfig(max_trade_loss_usd=500.0, max_daily_loss_usd=1500.0)


def _position(symbol="SPY", pnl=0.0, opened=TODAY - timedelta(days=1), price=100.0, qty=60):
    return Position(symbol=symbol, asset_class=AssetClass.STOCK, qty=qty, avg_price=100.0, current_price=price,
                    unrealized_pnl=pnl, opened_at=datetime(opened.year, opened.month, opened.day, 9, 35, tzinfo=NY))


def test_each_rule_buys_its_dip_and_never_buys_and_sells_the_same_bar():
    calm, weak = _daily(0.5), _daily(0.05)
    assert not sd.signals(calm, "ibs_reversal")[0].iloc[-1]
    assert sd.signals(weak, "ibs_reversal")[0].iloc[-1]
    drop = _daily()
    for i, c in ((-3, 124.0), (-2, 122.0), (-1, 119.0)):
        drop.iloc[i] = [c + 1, c + 1.2, c - 0.1, c]
    for name in sd.RULES:
        enter, leave = sd.signals(drop, name)
        assert enter.iloc[-1], name
        assert not (enter & leave).any(), name


async def test_orders_stay_inside_the_trade_and_daily_loss_limits():
    market = _Market({s: _daily(0.05) for s in sd.UNIVERSE})
    orders = await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=MORNING)
    assert len(orders) == 8                                       # $1,500 / 3% = $50k at $6,250 each
    assert all(o.max_risk_usd <= 500 and o.asset_class == AssetClass.STOCK for o in orders)
    assert sum(o.est_cost_usd for o in orders) <= 50_000
    held = [_position(s, qty=490) for s in ("SPY",)]              # $49k already in use
    assert await sd.swing_proposals(market, ACCOUNT, held, LIMITS, now=MORNING) == []


async def test_only_trades_near_the_open_and_skips_blocked_wide_or_broken_data():
    weak = {"SPY": _daily(0.05)}

    async def ask(market, now=MORNING, **kw):
        return await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=now, **kw)

    assert [o.symbol for o in await ask(_Market(weak))] == ["SPY"]
    assert await ask(_Market(weak), now=MORNING.replace(hour=11)) == []
    assert await ask(_Market(weak), blocked={"SPY"}) == []
    assert await ask(_Market(weak), disabled=set(sd.RULES)) == []
    assert await ask(_Market(weak, quote=(99.0, 101.0))) == []
    sd._BARS.clear()
    split, glitch = _daily(0.05), _daily(0.05)
    split.iloc[:-5] *= 2                                          # 2-for-1 split: adjusted, still trades
    assert [o.symbol for o in await ask(_Market({"SPY": split}))] == ["SPY"]
    assert sd._BARS["SPY"][1]["close"].iloc[0] == pytest.approx(100)
    sd._BARS.clear()
    glitch.iloc[:-5] *= 1.4                                       # not a split: don't trust it
    assert await ask(_Market({"SPY": glitch})) == []


async def test_daily_bars_are_fetched_once_a_day():
    market = _Market({})
    for _ in range(3):
        await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=MORNING)
    assert market.calls == len(sd.UNIVERSE)


async def test_exit_waits_for_a_finished_day_then_sells_the_bounce():
    s, late = sd.SWING_REGISTRY["ibs_reversal"], MORNING.replace(hour=15, minute=55)
    bounce = _Market({"SPY": _daily(0.9, close=140.0, high=140.2)})
    assert await s.exit_reason(_position(), bounce, MORNING) == "ibs_reversal_bounce"
    assert await s.exit_reason(_position(opened=TODAY), bounce, MORNING) is None
    assert await s.exit_reason(_position(), bounce, MORNING.replace(hour=8)) is None
    sd._BARS.clear()
    assert await s.exit_reason(_position(), _Market({}), late) is None      # not sold at the end of the day
    assert await s.exit_reason(_position(pnl=-500.0), _Market({}), late) == "swing_stop_loss"


async def test_loop_buys_shares_once_and_holds_them_past_the_close(monkeypatch):
    placed, closed, events = [], [], []

    class Broker:
        name = "ibkr_paper"

        async def place_order(self, p):
            placed.append(p)
            return BrokerOrder(f"o{len(placed)}", OrderStatus.SUBMITTED, 0, None, {})

        async def close_position(self, symbol):
            closed.append(symbol)
            return BrokerOrder("c", OrderStatus.SUBMITTED, 0, None, {})

        async def get_account(self):
            return SimpleNamespace(model_dump=lambda: {})

        async def get_positions(self):
            return [_position("SPY"), _position("NVDA")]

    class Clock(datetime):
        at = MORNING

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    broker, market = Broker(), _Market({"SPY": _daily(0.05)})
    bot = loop_module.AutoTradeLoop()
    monkeypatch.setattr(loop_module, "datetime", Clock)
    monkeypatch.setattr(sd, "datetime", Clock)

    async def value(x):
        return x

    async def record(**kw):
        return None

    async def event(kind, message, payload, severity="info"):
        events.append((kind, payload.get("symbol")))

    monkeypatch.setattr(loop_module, "record_broker_order", record)
    monkeypatch.setattr(bot, "_event", event)
    today: set[str] = set()
    monkeypatch.setattr(bot, "_symbols_traded_today", lambda: value(today))
    state = SimpleNamespace(pending_symbols=set(), committed_cost_usd=0.0, trades_today=0, daily_realized_pnl=0.0,
                            daily_unrealized_pnl=0.0, consecutive_losses=0, last_loss_at=None,
                            halted_until_next_session=False, market_session="regular")
    for _ in range(2):
        await bot._swing_entries(broker, market, ACCOUNT, [], state, LIMITS, set())
    assert [p.symbol for p in placed] == ["SPY"] and placed[0].strategy_name == "ibs_reversal"
    assert placed[0].limit_price == 100.07 and 0 < state.committed_cost_usd <= 6250

    monkeypatch.setattr(loop_module, "is_auto_trading_enabled", lambda: value(True))
    monkeypatch.setattr(loop_module, "get_broker", lambda: value(broker))
    monkeypatch.setattr(loop_module, "get_provider", lambda: value(market))
    monkeypatch.setattr(bot, "settings", SimpleNamespace(trading_mode=loop_module.TradingMode.AUTO))
    entry = {"SPY": sd.SWING_REGISTRY["ibs_reversal"], "NVDA": loop_module._DEFAULT_EXIT_STRATEGY}
    monkeypatch.setattr(bot, "_entry_context", lambda s: value((entry[s], _position().opened_at, None)))
    Clock.at = MORNING.replace(hour=15, minute=55)
    await bot.exit_check()
    assert closed == ["NVDA"]                                     # everything else still goes flat


async def test_symbols_traded_today_reads_orders_and_exits(db):
    from app.database.models import SystemEvent
    from app.database.session import session_factory

    async with session_factory()() as s:
        s.add(SystemEvent(kind="auto_exit", message="x", payload={"symbol": "XLU"}))
        await s.commit()
    assert "XLU" in await loop_module.AutoTradeLoop()._symbols_traded_today()
