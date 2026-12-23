"""Day trading index funds outside their normal range: a trial on the paper account."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from app.auto_trade import loop as loop_module
from app.models.domain import AssetClass, OrderType, Quote, Side
from app.risk.manager import AccountSnapshot, RiskConfig, RiskManager, RiskState
from app.strategies import intraday_trend as it
from app.strategies.swing_dip import NY

MARK = datetime(2026, 9, 16, 11, 0, tzinfo=NY)
LIMITS = RiskConfig(max_trade_loss_usd=500.0, max_daily_loss_usd=1500.0)
RANGE = it.Range(upper=101.0, lower=99.0, vwap=100.5)


def _bar(at, open_, close, vwap=None, volume=100):
    return SimpleNamespace(timestamp=at.astimezone(timezone.utc), open=open_, close=close, vwap=vwap or close, volume=volume)


def _history(days=16, move=0.01, last_close=100.0, short_day=None):
    """Every half hour closes `move` away from an open of 100."""
    out = []
    for d in pd.bdate_range(end=MARK.date() - timedelta(days=1), periods=days):
        for i in range(7 if d.date() == short_day else 13):
            at = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY) + timedelta(minutes=30 * i)
            out.append(_bar(at, 100.0, 100.0 * (1 + move * (-1) ** i)))
    out[-1].close = last_close
    return out


def _quote(symbol, price):
    return Quote(symbol=symbol, bid=price - 0.01, ask=price + 0.01, last=price, bid_size=1, ask_size=1, timestamp=MARK)


def _position(symbol="IVV", qty=30, avg=700.0):
    return SimpleNamespace(symbol=symbol, qty=qty, avg_price=avg, current_price=avg, asset_class=AssetClass.STOCK,
                           unrealized_pnl=0.0, opened_at=MARK)


def test_acts_on_half_hours_only():
    assert it.due(MARK) == MARK and it.due(MARK + timedelta(minutes=4)) == MARK
    assert it.due(MARK + timedelta(minutes=5)) is None
    for hour, minute, expected in ((9, 30, False), (10, 0, True), (15, 30, True), (16, 0, False)):
        assert (it.due(MARK.replace(hour=hour, minute=minute)) is not None) is expected
    assert it.due(datetime(2026, 12, 24, 11, 0, tzinfo=NY)) is None        # half day
    assert it.due(datetime(2026, 12, 25, 11, 0, tzinfo=NY)) is None


@pytest.mark.parametrize("held, price, want", [
    (0, 101.1, 1), (0, 98.9, -1), (0, 100.0, 0),
    (1, 101.1, 1), (1, 100.9, 0), (1, 98.0, -1),
    (-1, 98.0, -1), (-1, 99.1, 0), (-1, 102.0, 1),
])
def test_direction(held, price, want):
    assert it.target(held, price, RANGE) == want


def test_vwap_closes_a_trade_only_inside_the_range():
    high_vwap = it.Range(upper=101.0, lower=99.0, vwap=103.0)
    assert it.target(1, 102.0, high_vwap) == 1                             # still a breakout: closing would only reopen it
    assert it.target(1, 100.9, high_vwap) == 0


def test_normal_range_uses_open_and_yesterdays_close():
    r = it.normal_range(_history(last_close=102.0), 101.0, 101.5, MARK)
    assert r.upper == pytest.approx(102.0 * 1.01) and r.lower == pytest.approx(101.0 * 0.99) and r.vwap == 101.5


def test_normal_range_needs_enough_full_and_recent_days():
    assert it.normal_range(_history(days=13), 100.0, 100.0, MARK) is None
    history = _history(days=14)
    short = history[0].timestamp.astimezone(NY).date()
    assert it.normal_range(_history(days=14, short_day=short), 100.0, 100.0, MARK) is None
    assert it.normal_range(_history(), 100.0, 0.0, MARK) is None           # no trades yet today
    assert it.normal_range(_history(), 100.0, 100.0, MARK + timedelta(days=10)) is None


def test_size_fits_the_trade_limit_and_only_the_trial_may_short():
    account = AccountSnapshot(cash=700_000.0, equity=700_000.0, buying_power=700_000.0)
    order = it.entry("IVV", -1, _quote("IVV", 730.0), account.equity, 500.0, RANGE, 728.0)
    assert (order.side, order.order_type, order.qty) == (Side.SELL, OrderType.MARKET, 34)
    assert order.est_cost_usd <= 25_000 and order.max_risk_usd <= 500
    state = RiskState(market_session="regular")
    refused = RiskManager().evaluate_order(order, account, [], state, LIMITS)
    assert "short_stock_disabled" in refused.reasons
    trial = loop_module.replace(LIMITS, short_symbols=frozenset({"IVV"}))
    assert RiskManager().evaluate_order(order, account, [], state, trial).approved


class _Provider:
    def __init__(self, **prices):
        self.prices = prices

    async def get_quotes(self, symbols):
        return {s: _quote(s, self.prices[s]) for s in symbols if s in self.prices}


async def test_two_percent_stop_on_live_prices_both_ways():
    stop = it.IntradayTrend()
    assert not stop.holds_overnight                                        # the end-of-day exit sells it
    assert await stop.should_exit(_position(qty=30), None, _Provider(IVV=685.0))
    assert not await stop.should_exit(_position(qty=30), None, _Provider(IVV=687.0))
    assert await stop.should_exit(_position(qty=-30), None, _Provider(IVV=715.0))
    assert not await stop.should_exit(_position(qty=-30), None, _Provider(IVV=600.0))
    assert not await stop.should_exit(_position(), None, _Provider())      # no price, no guess


async def test_live_result_ignores_the_paper_fill():
    row = SimpleNamespace(payload={"signal_values": {"live_price": 702.0}})
    short = await it.live_result(_position(qty=-30, avg=650.0), row, _Provider(IVV=699.99))
    assert short["live_pnl_usd"] == pytest.approx((702.0 - 700.0) * 30 - 2.0)
    assert await it.live_result(_position(), None, _Provider(IVV=700.0)) == {}


async def test_alpaca_range_reads_history_once_and_vwap_every_time(monkeypatch):
    calls = []

    class Data:
        def get_stock_bars(self, req):
            calls.append((req.timeframe.amount, req.feed.value))
            if req.timeframe.amount == 30:
                return SimpleNamespace(data={"SPY": _history()})
            opening = MARK.replace(hour=9, minute=30)
            return SimpleNamespace(data={"SPY": [_bar(opening, 101.0, 101.0, 101.0, 300),
                                                 _bar(opening + timedelta(minutes=1), 101.0, 101.0, 105.0, 100)]})

    data = it.AlpacaRange(Data())
    r = await data.range_for("SPY", MARK)
    assert r.vwap == pytest.approx(102.0) and r.upper == pytest.approx(101.0 * 1.01)
    await data.range_for("SPY", MARK + timedelta(minutes=30))
    assert sorted(calls) == [(1, "iex"), (1, "iex"), (1, "sip"), (30, "sip")]


@pytest.fixture
def bot(monkeypatch):
    """The real check with a fake broker, account and prices."""
    async def value(x):
        return x

    class Broker:
        name = "ibkr_paper"

        def __init__(self):
            self.positions, self.closed = [], []

        async def get_account(self):
            return SimpleNamespace(equity=700_000.0)

        async def get_positions(self):
            return self.positions

        async def close_position(self, symbol):
            self.closed.append(symbol)
            self.positions = [p for p in self.positions if p.symbol != symbol]
            return SimpleNamespace(id="1")

    bot = loop_module.AutoTradeLoop()
    bot.broker, bot.orders, bot.events, bot.owner = Broker(), [], [], it.NAME
    bot.prices = {"SPY": 100.0, "IVV": 730.0, "QQQ": 100.0, "QQQM": 275.0}
    account = AccountSnapshot(cash=700_000.0, equity=700_000.0, buying_power=700_000.0)

    async def submit(broker, proposal, score, state):
        bot.orders.append((proposal.symbol, proposal.side.value, proposal.qty))
        return broker

    async def event(kind, message, payload, severity="info"):
        bot.events.append(payload)

    row = SimpleNamespace(payload={"signal_values": {"live_price": 731.0}})
    monkeypatch.setattr(bot, "settings", bot.settings.model_copy(update={
        "trading_mode": loop_module.TradingMode.AUTO, "intraday_trend_enabled": True, "trading_budget_usd": 0.0,
        "auto_trade_disabled_strategies": ""}))
    monkeypatch.setattr(bot, "_submit", submit)
    monkeypatch.setattr(bot, "_event", event)
    monkeypatch.setattr(bot, "_intraday_range", SimpleNamespace(range_for=lambda s, m: value(RANGE)))
    monkeypatch.setattr(bot, "_entry_context", lambda s: value((SimpleNamespace(name=bot.owner), None, row)))
    monkeypatch.setattr(loop_module, "is_auto_trading_enabled", lambda: value(True))
    monkeypatch.setattr(loop_module, "get_broker", lambda: value(bot.broker))
    monkeypatch.setattr(loop_module, "get_provider", lambda: value(_Provider(**bot.prices)))
    monkeypatch.setattr(loop_module, "load_risk_config", lambda **k: value(LIMITS))
    monkeypatch.setattr(loop_module, "load_runtime_risk_context", lambda *a, **k: value(SimpleNamespace(
        risk_account=account, positions=bot.broker.positions, state=RiskState(market_session="regular"))))
    return bot


async def test_buys_breakouts_shorts_breakdowns_and_otherwise_waits(bot):
    await bot.intraday_check(MARK)
    assert bot.orders == []
    bot.prices.update(SPY=101.5, QQQ=98.5)
    await bot.intraday_check(MARK)
    assert bot.orders == [("IVV", "buy", 34), ("QQQM", "sell", 90)]


async def test_closes_back_in_range_and_reverses(bot):
    bot.broker.positions = [_position(qty=34)]
    await bot.intraday_check(MARK)
    assert bot.broker.closed == ["IVV"] and bot.orders == []
    assert bot.events[0]["live_pnl_usd"] == pytest.approx((729.99 - 731.0) * 34 - 2.0)
    bot.broker.positions = [_position(qty=34)]
    bot.prices.update(SPY=98.0)
    await bot.intraday_check(MARK)
    assert bot.orders == [("IVV", "sell", 34)]


async def test_leaves_real_money_small_accounts_and_other_shares_alone(bot):
    bot.prices.update(SPY=101.5)
    bot.owner = "ibs_reversal"
    bot.broker.positions = [_position(qty=-5)]
    await bot.intraday_check(MARK)
    assert bot.broker.closed == [] and bot.orders == []
    bot.broker.positions = []
    bot.settings.trading_budget_usd = 500.0
    assert (await bot.intraday_check(MARK))["reason"] == "small_account"
    bot.settings.trading_budget_usd = 0.0
    bot.broker.name = "ibkr_live"
    assert (await bot.intraday_check(MARK))["reason"] == "paper_only"
    assert bot.orders == []
