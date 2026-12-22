"""Biggest fallers: what gets picked, order types, sizes, selling at the open, paper only."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.auto_trade import loop as loop_module
from app.brokers.base import BrokerOrder
from app.models.domain import AssetClass, OrderStatus, OrderType, Position
from app.risk.manager import RiskConfig
from app.strategies import overnight_fallers as f

NY = f.NY
CLOSING = datetime(2026, 9, 16, 15, 46, tzinfo=NY)                # a Wednesday
LIMITS = RiskConfig(max_trade_loss_usd=500.0, max_daily_loss_usd=1500.0)


def _today(change, range_position=0.1, prev=100.0, open_=None):
    price = prev * (1 + change)
    return f.Today(open=open_ or prev, high=price + 10 * (1 - range_position), low=price - 10 * range_position,
                   price=price)


class _Screen:
    def __init__(self, today, prev=100.0):
        self.prev, self.prices = {s: prev for s in today}, today

    async def liquid_stocks(self, now):
        return self.prev

    async def today(self, symbols, now):
        return {s: t for s, t in self.prices.items() if t}


def _position(symbol, opened, asset=AssetClass.STOCK):
    return Position(symbol=symbol, asset_class=asset, qty=30, avg_price=100.0, current_price=90.0,
                    unrealized_pnl=-300.0, opened_at=opened)


def test_picks_only_big_falls_near_the_low_deepest_first():
    prev = {s: 100.0 for s in "ABCDEFG"} | {"P": 5.2}
    today = {
        "A": _today(-0.06), "B": _today(-0.12), "C": _today(-0.04),
        "D": _today(-0.09, range_position=0.5),                   # bounced off the low
        "E": _today(-0.50, open_=50.0),                           # a 2-for-1 split, not a fall
        "F": f.Today(100, 90, 90, 90),                            # no range: halted or no data
        "P": _today(-0.10, prev=5.2),                             # under $5 now
    }
    assert [s for _, s, _ in f.pick(prev, today)] == ["B", "A"]


async def test_orders_go_to_the_closing_auction_within_the_limits():
    screen = _Screen({f"S{i:02d}": _today(-0.06 - i / 1000) for i in range(14)})
    orders = await f.faller_proposals(screen, LIMITS, now=CLOSING)
    assert [o.symbol for o in orders] == [f"S{i:02d}" for i in range(13, 3, -1)]
    assert all(o.order_type == OrderType.MARKET_ON_CLOSE and o.limit_price is None for o in orders)
    assert all(o.est_cost_usd <= 3000 and o.max_risk_usd <= 500 for o in orders)
    assert sum(o.est_cost_usd for o in orders) * 0.05 <= 1500     # a 1-in-100 night stays near the daily limit
    small = RiskConfig(max_trade_loss_usd=100.0, max_daily_loss_usd=1500.0)
    assert all(o.max_risk_usd <= 100 for o in await f.faller_proposals(screen, small, now=CLOSING))
    held = await f.faller_proposals(screen, LIMITS, now=CLOSING, blocked={"S13"})
    assert len(held) == 9 and "S03" not in [o.symbol for o in held]     # skipped, not replaced by a weaker one
    assert len(await f.faller_proposals(screen, LIMITS, now=CLOSING, slots=4)) == 4


async def test_skips_the_night_when_the_whole_market_is_falling():
    def market(n):
        return _Screen({f"S{i:02d}": _today(-0.06 - i / 1000) for i in range(n)} | {"UP": _today(0.02)})

    assert len(await f.faller_proposals(market(30), LIMITS, now=CLOSING)) == 10
    assert await f.faller_proposals(market(31), LIMITS, now=CLOSING) == []


async def test_no_orders_outside_the_window_or_on_incomplete_data():
    screen = _Screen({"A": _today(-0.1)})
    for at in (CLOSING.replace(minute=44), CLOSING.replace(minute=50), CLOSING.replace(hour=11),
               datetime(2026, 12, 24, 12, 46, tzinfo=NY), datetime(2026, 9, 19, 15, 46, tzinfo=NY)):
        assert await f.faller_proposals(screen, LIMITS, now=at) == []
    assert not f.time_to_prepare(CLOSING.replace(hour=14, minute=0)) and f.time_to_prepare(CLOSING.replace(hour=15, minute=0))
    screen = _Screen({"A": _today(-0.1), "B": None, "C": None})   # most prices missing
    assert await f.faller_proposals(screen, LIMITS, now=CLOSING) == []


async def test_sells_in_the_next_opening_auction_or_right_after_it():
    s = f.OvernightFallers()
    friday = datetime(2026, 9, 18, 16, 0, tzinfo=NY)

    async def at(day, hour, minute):
        return await s.exit_reason(_position("A", friday), None, datetime(2026, 9, day, hour, minute, tzinfo=NY))

    assert await at(18, 16, 5) is None and await at(18, 19, 0) is None
    assert await at(19, 10, 0) is None and await at(21, 3, 0) is None         # weekend, too early on Monday
    assert await at(21, 4, 0) == f.SELL_AT_OPEN and await at(21, 9, 24) == f.SELL_AT_OPEN
    assert await at(21, 9, 26) is None and await at(21, 9, 31) is None        # the auction is running
    assert await at(21, 9, 32) == f.SELL_NOW and await at(21, 16, 1) is None


def _bars(n=15, volume=2_000_000, close=20.0, span=1.0, last=datetime(2026, 9, 15, 4, tzinfo=timezone.utc)):
    return [SimpleNamespace(timestamp=last - timedelta(days=n - 1 - i), open=close, high=close + span / 2,
                            low=close - span / 2, close=close, volume=volume) for i in range(n)]


async def test_stock_list_keeps_liquid_common_stocks_with_yesterdays_close(monkeypatch):
    from app.universe import loader

    history = {f"L{chr(65 + i // 26)}{chr(65 + i % 26)}": _bars(close=20 + i / 100) for i in range(400)}
    split = _bars()
    for b in split[-3:]:
        b.open = b.close = 2.0
    history |= {"THIN": _bars(volume=10_000), "CHEAP": _bars(close=3.0), "CALM": _bars(span=0.1), "NEW": _bars(n=9),
                "SPLIT": split, "OLD": _bars(last=datetime(2026, 9, 11, 4, tzinfo=timezone.utc))}
    asked = []

    class Client:
        def get_stock_bars(self, req):
            asked.extend(req.symbol_or_symbols)
            return SimpleNamespace(data={s: history[s] for s in req.symbol_or_symbols if s in history})

    record = lambda s, name="Common Stock", etf=False: SimpleNamespace(  # noqa: E731
        symbol=s, name=name, exchange="NYSE", tradable=True, etf=etf)
    records = [record(s) for s in history] + [record("SPY", etf=True), record("ABCW", "Abc Corp Warrants")]

    async def universe():
        return records

    monkeypatch.setattr(loader, "load_universe", universe)
    screen = f.AlpacaScreen(Client())
    found = await screen.liquid_stocks(CLOSING)
    assert len(found) == 400 and found["LAB"] == pytest.approx(20.01)
    assert "SPY" not in asked and "ABCW" not in asked
    n = len(asked)
    await screen.liquid_stocks(CLOSING)
    assert len(asked) == n                                        # once a day
    history.clear()
    with pytest.raises(RuntimeError):                             # never trade on a broken list
        await f.AlpacaScreen(Client()).liquid_stocks(CLOSING)


async def test_todays_prices_use_the_newest_trade_and_skip_old_days():
    def snap(price, minute, day=16):
        bar = SimpleNamespace(timestamp=datetime(2026, 9, day, 4, tzinfo=timezone.utc), open=100, high=101, low=91)
        return SimpleNamespace(daily_bar=bar, latest_trade=SimpleNamespace(
            price=price, timestamp=datetime(2026, 9, 16, 19, minute, tzinfo=timezone.utc)))

    class Client:
        def get_stock_snapshot(self, req):
            if req.feed.value == "delayed_sip":
                return {"A": snap(92, 30), "B": snap(92, 30), "C": snap(92, 30, day=15)}
            return {"A": snap(90, 45), "B": snap(99, 1), "C": snap(90, 45)}

    out = await f.AlpacaScreen(Client()).today(["A", "B", "C", "D"], CLOSING)
    assert out == {"A": f.Today(100, 101, 90, 90), "B": f.Today(100, 101, 91, 92)}


@pytest.fixture
def bot(monkeypatch):
    class Clock(datetime):
        at = CLOSING

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    async def value(x):
        return x

    async def record(**kw):
        return None

    bot = loop_module.AutoTradeLoop()
    bot.clock, bot.value, bot.events, bot.ordered = Clock, value, [], set()
    monkeypatch.setattr(loop_module, "datetime", Clock)
    monkeypatch.setattr(f, "datetime", Clock)
    monkeypatch.setattr(loop_module, "record_broker_order", record)
    monkeypatch.setattr(bot, "_strategies_ordered_today", lambda: value(bot.ordered))

    async def event(kind, message, payload, severity="info"):
        bot.events.append((kind, payload.get("symbol")))

    monkeypatch.setattr(bot, "_event", event)
    return bot


class _Broker:
    name, supports_auctions = "ibkr_paper", True

    def __init__(self, positions=(), refuse=()):
        self.positions, self.refuse, self.placed, self.closed = list(positions), refuse, [], []

    async def place_order(self, p):
        if p.symbol in self.refuse:
            raise RuntimeError("IBKR rejected order: no auction for this stock")
        self.placed.append(p)
        return BrokerOrder(p.symbol, OrderStatus.SUBMITTED, 0, None, {})

    async def close_position(self, symbol, **kw):
        self.closed.append((symbol, kw))
        return BrokerOrder("c", OrderStatus.SUBMITTED, 0, None, {})

    async def get_account(self):
        return SimpleNamespace(model_dump=lambda: {})

    async def get_positions(self):
        return self.positions


async def test_loop_sends_the_orders_once_a_day_and_survives_a_refusal(bot):
    bot._screen = _Screen({"A": _today(-0.1), "B": _today(-0.09), "C": _today(-0.08)})
    account = SimpleNamespace(equity=700_000.0, buying_power=700_000.0)
    state = SimpleNamespace(pending_symbols=set(), committed_cost_usd=0.0, trades_today=0, daily_realized_pnl=0.0,
                            daily_unrealized_pnl=0.0, consecutive_losses=0, last_loss_at=None,
                            halted_until_next_session=False, market_session="regular")
    broker = _Broker(refuse={"B"})
    await bot._faller_entries(broker, account, [], state, LIMITS)
    assert [(p.symbol, p.order_type) for p in broker.placed] == [
        ("A", OrderType.MARKET_ON_CLOSE), ("C", OrderType.MARKET_ON_CLOSE)]
    bot.ordered.add(f.NAME)
    await bot._faller_entries(broker, account, [], state, LIMITS)
    assert len(broker.placed) == 2


def test_never_runs_on_a_real_money_account(bot):
    def allowed(disabled=frozenset(), **kw):
        return bot._fallers_allowed(SimpleNamespace(**{"name": "ibkr_paper", "supports_auctions": True} | kw), disabled)

    bot.settings = bot.settings.model_copy(update={"overnight_fallers_enabled": True})
    assert allowed()
    assert not allowed(name="ibkr_live") and not allowed(name="alpaca_paper", supports_auctions=False)
    assert not allowed(disabled={f.NAME})
    bot.settings = bot.settings.model_copy(update={"overnight_fallers_enabled": False})
    assert not allowed()


async def test_loop_holds_overnight_then_sells_at_the_open_once(bot, monkeypatch):
    bought = datetime(2026, 9, 16, 16, 0, tzinfo=NY)
    broker = _Broker([_position("A", bought)])
    traded = set()
    monkeypatch.setattr(loop_module, "is_auto_trading_enabled", lambda: bot.value(True))
    monkeypatch.setattr(loop_module, "get_broker", lambda: bot.value(broker))
    monkeypatch.setattr(loop_module, "get_provider", lambda: bot.value(None))
    monkeypatch.setattr(bot, "settings", SimpleNamespace(trading_mode=loop_module.TradingMode.AUTO))
    monkeypatch.setattr(bot, "_symbols_traded_today", lambda: bot.value(traded))
    strategy = loop_module._OVERNIGHT_REGISTRY[f.NAME]
    monkeypatch.setattr(bot, "_entry_context", lambda s: bot.value((strategy, bought, None)))
    bot.clock.at = bought + timedelta(minutes=1)
    await bot.exit_check()
    assert broker.closed == []                                    # not flattened at the end of the day
    bot.clock.at = datetime(2026, 9, 17, 8, 0, tzinfo=NY)
    await bot.exit_check()
    traded.add("A")
    await bot.exit_check()
    assert broker.closed == [("A", {"at_open": True})]
    bot.clock.at = datetime(2026, 9, 17, 9, 33, tzinfo=NY)        # the auction didn't sell it
    await bot.exit_check()
    assert broker.closed[1:] == [("A", {})]
