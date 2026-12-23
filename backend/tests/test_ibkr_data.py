"""IBKR market data provider and the Alpaca→IBKR auto switch."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.data import ibkr_provider as ibp
from app.data.auto_switch import AutoSwitchMarketDataProvider
from app.data.ibkr_provider import IBKRMarketDataProvider, parse_trading_hours
from app.models.domain import OptionRight

NAN = float("nan")


def _ticker(contract, bid=NAN, ask=NAN, last=NAN, close=NAN, delta=None, mdt=None):
    return SimpleNamespace(
        contract=contract, bid=bid, ask=ask, last=last, close=close, bidSize=5, askSize=7,
        volume=120, time=None, marketDataType=mdt,
        modelGreeks=SimpleNamespace(delta=delta, undPrice=None) if delta is not None else None,
        callOpenInterest=300, putOpenInterest=200,
    )


def _opt(symbol, exp: date, strike, right):
    return SimpleNamespace(
        secType="OPT", symbol=symbol, lastTradeDateOrContractMonth=exp.strftime("%Y%m%d"),
        strike=float(strike), right=right, tradingClass=symbol, localSymbol="",
    )


class FakeIB:
    """Just enough of ib_async.IB for the data provider."""

    def __init__(self, spot=100.0, delayed=False, expiries=None):
        self.spot = spot
        self.delayed = delayed
        self.expiries = expiries or []
        self.subscribed: list = []
        self.max_lines = 0
        self.history_calls: list = []
        self.news_calls: list = []
        self.smart_dark: set = set()

    def isConnected(self):
        return True

    def reqMarketDataType(self, t):
        self.mdt = t

    async def qualifyContractsAsync(self, c):
        c.conId = 1000 + len(c.symbol)
        c.primaryExchange = "NASDAQ"
        return [c]

    async def reqSecDefOptParamsAsync(self, symbol, fut_exchange, sec_type, con_id):
        return [SimpleNamespace(tradingClass=symbol, exchange="SMART",
                                expirations=[d.strftime("%Y%m%d") for d in self.expiries])]

    async def reqContractDetailsAsync(self, contract):
        if getattr(contract, "secType", "") == "STK":
            return [SimpleNamespace(liquidHours="", timeZoneId="US/Eastern", contract=contract)]
        exp = datetime.strptime(contract.lastTradeDateOrContractMonth, "%Y%m%d").date()
        strikes = [self.spot + 5 * k for k in range(-20, 21)]
        return [SimpleNamespace(contract=_opt(contract.symbol, exp, k, r)) for k in strikes for r in ("C", "P")]

    def reqMktData(self, c, generic="", snapshot=False, regulatory=False):
        self.subscribed.append(c)
        self.max_lines = max(self.max_lines, len(self.subscribed))
        mdt = 3 if self.delayed else None
        if getattr(c, "secType", "") == "STK":
            if c.symbol in self.smart_dark and c.exchange == "SMART":
                return _ticker(c, mdt=mdt)
            return _ticker(c, bid=self.spot - 0.05, ask=self.spot + 0.05, last=self.spot, mdt=mdt)
        moneyness = (self.spot - c.strike) / self.spot
        delta = max(0.01, min(0.99, 0.5 + 3 * moneyness))
        delta = delta if c.right == "C" else delta - 1
        return _ticker(c, bid=2.0, ask=2.2, delta=delta, mdt=mdt)

    def cancelMktData(self, c):
        self.subscribed.remove(c)

    async def reqHistoricalDataAsync(self, contract, end, duration, bar_size, what, rth, fmt=1):
        self.history_calls.append((contract.symbol, end, duration, bar_size))
        assert rth == (bar_size == "1 day")                       # only daily bars skip extended hours
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        if bar_size == "1 day":
            return [SimpleNamespace(date=(now - timedelta(days=i)).date(), open=1, high=2, low=0.5,
                                    close=1.5, volume=10, average=1.2) for i in range(5, -1, -1)]
        return [SimpleNamespace(date=now - timedelta(minutes=5 * i), open=1, high=2, low=0.5,
                                close=1.5, volume=10, average=-1) for i in range(800, -1, -1)]

    async def reqNewsProvidersAsync(self):
        return [SimpleNamespace(code="BRFG"), SimpleNamespace(code="DJNL")]

    async def reqHistoricalNewsAsync(self, con_id, codes, start, end, total):
        self.news_calls.append(codes)
        return [SimpleNamespace(time=datetime(2026, 12, 22, 15, 0), providerCode="DJNL", articleId="DJ$1",
                                headline="{A:800015:L:en:K:-0.97:C:0.97}Apple shares fall on probe")]


@pytest.fixture(autouse=True)
def _fast_stream(monkeypatch):
    monkeypatch.setattr(ibp, "_STREAM_DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(ibp, "_STOCK_DEADLINE_SECONDS", 0.3)


def _weekly(n=7):
    """Upcoming Fridays plus some daily expiries."""
    today = date.today()
    fridays = [today + timedelta(days=(4 - today.weekday()) % 7 + 7 * i) for i in range(n)]
    dailies = [f - timedelta(days=1) for f in fridays]
    return sorted({*fridays, *dailies})


async def test_quotes():
    p = IBKRMarketDataProvider(ib=FakeIB(spot=250.0))
    q = await p.get_quote("AAPL")
    assert (q.bid, q.ask, q.last) == (249.95, 250.05, 250.0)


async def test_quote_retries_primary_exchange_when_smart_is_empty():
    ib = FakeIB(spot=389.0)
    ib.smart_dark = {"TSLA"}
    q = await IBKRMarketDataProvider(ib=ib).get_quote("TSLA")
    assert q.last == 389.0


async def test_chain_uses_window_weeklies_and_nearest_strikes():
    ib = FakeIB(spot=100.0, expiries=_weekly())
    p = IBKRMarketDataProvider(ib=ib)
    chain = await p.get_options_chain("AAPL", min_dte=8, max_dte=22)

    exps = {c.expiration.date() for c in chain}
    today = date.today()
    assert exps and all(8 <= (d - today).days <= 22 for d in exps)
    assert all(d.weekday() == 4 for d in exps)               # dailies dropped
    per = len(chain) / len(exps)
    assert per == 2 * min(41, 2 * ibp._STRIKES_EACH_SIDE)    # nearest strikes, both rights
    assert ib.max_lines <= ibp._STREAM_BATCH                 # never over the line limit
    assert ib.subscribed == []                               # everything cancelled
    atm_call = min((c for c in chain if c.right == OptionRight.CALL), key=lambda c: abs(c.strike - 100))
    assert atm_call.delta == pytest.approx(0.5) and atm_call.bid == 2.0 and atm_call.open_interest == 300


def test_weekly_expiries_around_holidays_and_midweek_ranges():
    from app.data.option_math import weekly_expiries

    thu, fri = date(2027, 1, 14), date(2027, 1, 15)
    assert weekly_expiries([date(2027, 1, 8), thu]) == {date(2027, 1, 8)}      # the range ends before Friday
    assert weekly_expiries([thu, fri]) == {fri}
    assert weekly_expiries([date(2026, 12, 30), date(2026, 12, 31)]) == {date(2026, 12, 31)}   # Friday is a holiday
    assert weekly_expiries([date(2027, 1, 13)]) == {date(2027, 1, 13)}         # same-day options


async def test_chain_for_one_day_keeps_a_daily_expiry():
    today = date.today()
    ib = FakeIB(spot=100.0, expiries=sorted({today, *_weekly()}))
    chain = await IBKRMarketDataProvider(ib=ib).get_options_chain("AAPL", min_dte=0, max_dte=0)
    assert {c.expiration.date() for c in chain} <= {today}
    assert chain or ibp.datetime.now(timezone.utc).date() != today


async def test_chain_is_cached_per_expiry():
    ib = FakeIB(spot=100.0, expiries=_weekly())
    p = IBKRMarketDataProvider(ib=ib)
    await p.get_options_chain("AAPL", min_dte=8, max_dte=22)
    seen = ib.max_lines
    ib.max_lines = 0
    await p.get_options_chain("AAPL", min_dte=8, max_dte=22)
    assert ib.max_lines <= 1 and seen > 1   # second call only re-quotes the stock


async def test_option_quote_by_occ_symbol():
    exp = _weekly()[3]
    p = IBKRMarketDataProvider(ib=FakeIB(spot=100.0, expiries=[exp]))
    occ = f"AAPL{exp.strftime('%y%m%d')}P00095000"
    q = await p.get_option_quote(occ)
    assert q.symbol == occ and q.right == OptionRight.PUT and q.strike == 95.0
    assert (q.bid, q.ask) == (2.0, 2.2) and q.delta < 0


async def test_bars_are_utc_ordered_limited_and_cached():
    ib = FakeIB()
    p = IBKRMarketDataProvider(ib=ib)
    end = datetime.now(timezone.utc)
    bars = await p.get_bars("AAPL", "5Min", end - timedelta(days=20), end)
    assert len(bars) == 500 and bars[-1].timestamp >= end - timedelta(minutes=6)
    assert bars == sorted(bars, key=lambda b: b.timestamp) and bars[-1].vwap is None
    await p.get_bars("AAPL", "5Min", end - timedelta(days=20), end)
    assert len(ib.history_calls) == 1          # identical request inside 15s is served from cache
    assert ib.history_calls[0][1:] == ("", "20 D", "5 mins")
    daily = await p.get_bars("AAPL", "1Day", end - timedelta(days=120), end)
    assert daily[-1].timestamp.tzinfo is not None and daily[-1].vwap == 1.2


async def test_news_strips_ibkr_metadata():
    p = IBKRMarketDataProvider(ib=FakeIB())
    [item] = await p.get_news(["AAPL"], lookback_hours=6)
    assert item.headline == "Apple shares fall on probe"
    assert item.source == "DJNL" and item.symbols == ["AAPL"] and item.created_at.tzinfo


def test_trading_hours_handle_holidays_and_half_days():
    sessions = parse_trading_hours(
        "20261223:0930-20261223:1600;20261224:0930-20261224:1300;20261225:CLOSED", "US/Eastern")
    assert len(sessions) == 2
    assert sessions[1] == (datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc),
                           datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc))


async def test_realtime_check():
    exps = _weekly()
    assert await IBKRMarketDataProvider(ib=FakeIB(expiries=exps)).data_is_realtime() is True
    assert await IBKRMarketDataProvider(ib=FakeIB(expiries=exps, delayed=True)).data_is_realtime() is False


# ── auto switch ───────────────────────────────────────────────────────────

class _Source:
    def __init__(self, name, realtime=None, connected=True):
        self.name = name
        self.realtime = realtime
        self.connected = connected
        self.calls = 0
        self.fail = None

    def is_connected(self):
        return self.connected

    async def connect(self):
        if not self.connected:
            raise ConnectionError("gateway down")

    async def data_is_realtime(self):
        return self.realtime

    async def get_quote(self, symbol):
        self.calls += 1
        if not self.connected:
            raise ConnectionError("not connected")
        if self.fail:
            raise self.fail
        return self.name


async def test_auto_switch_stays_on_fallback_while_ibkr_is_delayed():
    ibkr, alpaca = _Source("ibkr", realtime=False), _Source("alpaca")
    md = AutoSwitchMarketDataProvider(ibkr, alpaca, check_seconds=0)
    await md.connect()
    assert await md.get_quote("AAPL") == "alpaca" and md.name == "alpaca"


async def test_auto_switch_moves_to_ibkr_when_realtime_and_back_when_down():
    ibkr, alpaca = _Source("ibkr", realtime=True), _Source("alpaca")
    md = AutoSwitchMarketDataProvider(ibkr, alpaca, check_seconds=0)
    await md.connect()
    assert await md.get_quote("AAPL") == "ibkr" and md.using_ibkr

    ibkr.realtime = None                       # can't tell (weekend): keep IBKR
    await md.refresh()
    assert await md.get_quote("AAPL") == "ibkr"

    ibkr.connected = False                     # nightly Gateway restart
    assert await md.get_quote("AAPL") == "alpaca" and not md.using_ibkr


async def test_auto_switch_rechecks_in_the_background():
    ibkr, alpaca = _Source("ibkr", realtime=False), _Source("alpaca")
    md = AutoSwitchMarketDataProvider(ibkr, alpaca, check_seconds=0)
    await md.connect()
    ibkr.realtime = True                       # account just subscribed
    assert await md.get_quote("AAPL") == "alpaca"   # this call isn't held up by the check
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert md.using_ibkr and await md.get_quote("AAPL") == "ibkr"


async def test_auto_switch_falls_back_for_a_failed_ibkr_call():
    ibkr, alpaca = _Source("ibkr", realtime=True), _Source("alpaca")
    md = AutoSwitchMarketDataProvider(ibkr, alpaca, check_seconds=3600)
    await md.connect()
    ibkr.fail = TimeoutError("IBKR AAPL quote timed out")
    assert await md.get_quote("AAPL") == "alpaca"
    assert md.using_ibkr                       # still connected: one failed call doesn't switch
