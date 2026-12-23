"""ETF dip strategies: signals, size limits, overnight holding, and the loop around them."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from app.auto_trade import loop as loop_module
from app.brokers.base import BrokerOrder
from app.models.domain import AssetClass, Bar, OrderStatus, Position, Quote
from app.risk.manager import AccountSnapshot, RiskConfig
from app.strategies import swing_dip as sd

NY = sd.NY
TODAY = date(2026, 9, 16)                                         # a Wednesday
YESTERDAY = TODAY - timedelta(days=1)
MORNING = datetime(2026, 9, 16, 9, 35, tzinfo=NY)
CLOSING = datetime(2026, 9, 16, 15, 50, tzinfo=NY)


def _days(n=260, last=TODAY):
    return [d.date() for d in pd.bdate_range(end=last, periods=n)]


def _daily(ibs=0.5, day=TODAY, **last):
    """A steady uptrend whose final bar closes at the given point of its range."""
    close = [100 + i * 0.1 for i in range(260)]
    d = pd.DataFrame({"open": close, "high": [c + 1 for c in close], "low": [c - 1 for c in close], "close": close},
                     index=_days(last=day))
    d.iloc[-1, d.columns.get_loc("low")] = close[-1] - 2 * ibs
    d.iloc[-1, d.columns.get_loc("high")] = close[-1] + 2 * (1 - ibs)
    for k, v in last.items():
        d.iloc[-1, d.columns.get_loc(k)] = v
    return d


class _Market:
    """Quotes trade at the frame's last close; the bar for today still shows an older price."""

    def __init__(self, frames, quote=None):
        self.frames, self.quote, self.long_calls = frames, quote, 0

    def _frame(self, symbol):
        return self.frames.get(symbol, _daily())

    async def get_bars(self, symbol, timeframe, start, end, **_):
        assert timeframe == "1Day"
        self.long_calls += (end - start).days > 30
        bars = [Bar(symbol=symbol, timestamp=datetime(i.year, i.month, i.day, 4, tzinfo=timezone.utc),
                    open=r.open, high=r.high, low=r.low, close=r.close, volume=1)
                for i, r in self._frame(symbol).iterrows()]
        if bars[-1].timestamp.date() == TODAY:
            bars[-1] = bars[-1].model_copy(update={"close": bars[-1].high})
        return [b for b in bars if start <= b.timestamp <= end]

    async def get_quotes(self, symbols):
        out = {}
        for s in symbols:
            price = float(self._frame(s)["close"].iloc[-1])
            bid, ask = self.quote or (price - 0.01, price + 0.01)
            out[s] = Quote(symbol=s, bid=bid, ask=ask, last=bid, bid_size=1, ask_size=1, timestamp=CLOSING)
        return out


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
    orders = await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=CLOSING)
    assert len(orders) == 8                                       # $1,500 / 3% = $50k at $6,250 each
    assert all(o.max_risk_usd <= 500 and o.asset_class == AssetClass.STOCK for o in orders)
    assert sum(o.est_cost_usd for o in orders) <= 50_000
    held = [_position(s, qty=490) for s in ("SPY",)]              # $49k already in use
    assert await sd.swing_proposals(market, ACCOUNT, held, LIMITS, now=CLOSING) == []


async def test_only_trades_near_the_close_and_skips_blocked_wide_or_broken_data():
    weak = {"SPY": _daily(0.05)}

    async def ask(market, now=CLOSING, **kw):
        return await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=now, **kw)

    assert [o.symbol for o in await ask(_Market(weak))] == ["SPY"]
    for hour, minute in ((9, 35), (15, 30), (15, 58), (16, 5)):
        assert await ask(_Market(weak), now=CLOSING.replace(hour=hour, minute=minute)) == []
    assert await ask(_Market({"SPY": _daily(0.05, day=YESTERDAY)})) == []      # no bar for today yet
    sd._BARS.clear()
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


async def test_buys_in_the_closing_auction_while_it_takes_orders():
    async def order(minute, **kw):
        market = _Market({"SPY": _daily(0.05)})
        [o] = await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=CLOSING.replace(minute=minute), **kw)
        return o

    auction, late, unsupported = await order(46, auctions=True), await order(52, auctions=True), await order(46)
    assert (auction.order_type, auction.limit_price) == (sd.OrderType.MARKET_ON_CLOSE, None)
    assert auction.est_cost_usd == late.est_cost_usd and auction.max_risk_usd <= 500
    assert late.order_type is None and late.limit_price and unsupported.limit_price == late.limit_price


async def test_daily_bars_are_fetched_once_a_day():
    market = _Market({})
    for _ in range(3):
        await sd.swing_proposals(market, ACCOUNT, [], LIMITS, now=CLOSING)
    assert market.long_calls == len(sd.UNIVERSE)


def test_entry_window_follows_half_days_and_holidays():
    def at(month, day, hour, minute):
        return sd.in_entry_window(datetime(2026, month, day, hour, minute, tzinfo=NY))

    assert at(9, 16, 15, 45) and at(9, 16, 15, 57) and not at(9, 16, 15, 44)
    assert at(12, 24, 12, 50) and not at(12, 24, 15, 50)          # closes at 1pm
    assert not at(12, 25, 15, 50) and not at(12, 26, 15, 50)      # Christmas, Saturday


async def test_exit_waits_for_a_finished_day_then_sells_the_bounce():
    s, late = sd.SWING_REGISTRY["ibs_reversal"], MORNING.replace(hour=15, minute=55)
    bounce = _Market({"SPY": _daily(0.9, day=YESTERDAY, close=140.0, high=140.2)})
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
        at = CLOSING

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
    assert placed[0].limit_price == round(125.91 * 1.0005, 2) and 0 < state.committed_cost_usd <= 6250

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


async def test_small_account_holds_one_dip_with_all_its_money():
    market = _Market({s: _daily(0.05) for s in sd.UNIVERSE})
    small = SimpleNamespace(equity=500.0, buying_power=500.0)
    [order] = await sd.swing_proposals(market, small, [], LIMITS, now=CLOSING)
    assert order.qty == 3 and 370 < order.est_cost_usd <= 490     # three whole shares at $126
    assert order.max_risk_usd <= 40
    held = [_position("SPY", qty=4)]
    assert await sd.swing_proposals(market, small, held, LIMITS, now=CLOSING) == []
    assert sd.position_budget(9_999, 500.0) == 6250.0             # the dollar limit still applies
    assert not sd.is_small(10_000)


async def test_stale_option_buys_are_canceled_but_new_ones_and_shares_are_kept(db):
    from app.database.models import OrderRow
    from app.database.session import session_factory

    now = CLOSING.astimezone(timezone.utc)
    canceled = []

    class Broker:
        name = "ibkr_paper"

        async def cancel_order(self, order_id):
            canceled.append(order_id)
            return True

    def row(oid, minutes, **kw):
        values = {"account": "ibkr_paper", "symbol": "NVDA270129C00200000", "asset_class": "option", "side": "buy",
                  "status": "submitted"} | kw
        return OrderRow(qty=1, order_type="limit", broker_order_id=oid, created_at=now - timedelta(minutes=minutes),
                        **values)

    async with session_factory()() as s:
        s.add_all([row("old", 11), row("new", 2), row("filled", 30, status="filled"), row("sell", 30, side="sell"),
                   row("shares", 30, asset_class="stock"), row("other", 30, account="alpaca_paper")])
        await s.commit()
    bot = loop_module.AutoTradeLoop()
    await bot._cancel_stale_option_entries(Broker(), CLOSING, all_of_them=False)
    assert canceled == ["old"]
    canceled.clear()
    await bot._cancel_stale_option_entries(Broker(), CLOSING, all_of_them=True)
    assert sorted(canceled) == ["new", "old"]


async def test_options_stop_before_the_close_and_only_use_the_allowed_stocks(monkeypatch):
    from app.market.session import classify_us_equity_session

    class Clock(datetime):
        at = MORNING

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    scanned, swings = [], []

    class Option:
        name, min_equity, enabled = "opt", 0, True

        async def scan(self, symbol, account, provider):
            scanned.append(symbol)
            return []

    async def value(x):
        return x

    async def swing(broker, *a, **k):
        swings.append(Clock.at)
        return broker

    bot = loop_module.AutoTradeLoop()
    account = AccountSnapshot(cash=700_000.0, equity=700_000.0, buying_power=700_000.0)
    state = SimpleNamespace(pending_symbols=set(), committed_cost_usd=0.0, trades_today=0, daily_realized_pnl=0.0,
                            daily_unrealized_pnl=0.0, consecutive_losses=0, last_loss_at=None,
                            halted_until_next_session=False, market_session="regular")
    context = SimpleNamespace(broker_account=account, positions=[], risk_account=account, state=state)
    settings = bot.settings.model_copy(update={
        "trading_mode": loop_module.TradingMode.AUTO, "swing_strategies_enabled": True,
        "auto_trade_option_symbols": "SPY, nvda", "trading_budget_usd": 0.0})
    monkeypatch.setattr(bot, "settings", settings)
    monkeypatch.setattr(bot, "_swing_entries", swing)
    monkeypatch.setattr(loop_module, "datetime", Clock)
    monkeypatch.setattr(loop_module, "classify_us_equity_session", lambda: classify_us_equity_session(Clock.at))
    monkeypatch.setattr(loop_module, "is_auto_trading_enabled", lambda: value(True))
    monkeypatch.setattr(loop_module, "get_broker", lambda: value(SimpleNamespace(name="ibkr_paper")))
    monkeypatch.setattr(loop_module, "get_provider", lambda: value(object()))
    monkeypatch.setattr(loop_module, "load_runtime_risk_context", lambda *a, **k: value(context))
    monkeypatch.setattr(loop_module, "load_risk_config", lambda **k: value(LIMITS))
    monkeypatch.setattr(loop_module, "_detect_market_regime", lambda p: value("bullish"))
    monkeypatch.setattr(loop_module, "derived_watchlist", lambda: value(["SPY", "NVDA", "XLF", "META"]))
    monkeypatch.setattr(loop_module, "STRATEGY_REGISTRY", {"long_directional": Option()})

    await bot.scan_and_trade()
    assert scanned == ["SPY", "NVDA"] and swings == []            # options only, all day
    scanned.clear()
    for at in (CLOSING, datetime(2026, 12, 24, 12, 50, tzinfo=NY)):
        Clock.at = at
        assert (await bot.scan_and_trade())["reason"] == "eod_no_new_entries"
    assert scanned == [] and len(swings) == 2                     # ETF shares only near the close
    Clock.at = CLOSING.replace(minute=58)
    await bot.scan_and_trade()
    assert len(swings) == 2

    monkeypatch.setattr(bot, "settings", settings.model_copy(update={"trading_budget_usd": 500.0}))
    seen = []

    async def small_swing(broker, provider, account, positions, state, config, disabled, find):
        seen.append((account.equity, account.buying_power, config.max_trade_pct_equity, config.max_trade_loss_usd,
                     find.__name__))
        return broker

    monkeypatch.setattr(bot, "_swing_entries", small_swing)
    Clock.at = CLOSING
    await bot.scan_and_trade()
    Clock.at = MORNING
    assert (await bot.scan_and_trade())["reason"] == "small_account"
    assert scanned == [] and seen == [(500.0, 500.0, 1.0, 500.0, "index_proposals")]  # no options

    monkeypatch.setattr(bot, "settings", bot.settings.model_copy(update={"small_account_strategy": "dips"}))
    Clock.at = CLOSING
    await bot.scan_and_trade()
    assert seen[-1][-1] == "swing_proposals"
