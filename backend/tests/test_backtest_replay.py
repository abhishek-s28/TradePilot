"""The replay backtest is only worth trusting if strategies cannot see ahead."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.backtest.replay import (
    BAR, COMMISSION_ROUND_TRIP, ExitPolicy, ReplayMarket, Signal, generate_signals, non_overlapping,
    simulate, summarize,
)
from app.models.domain import NewsItem
from app.strategies import alpaca_auto

OPEN = datetime(2026, 9, 14, 13, 30, tzinfo=timezone.utc)      # Monday 9:30 ET


def _bars(days=5, drift=0.0):
    idx = [OPEN + timedelta(days=d, minutes=5 * i) for d in range(days) for i in range(78)]
    px = 100 + drift * np.arange(len(idx))
    return pd.DataFrame({"open": px, "high": px + .1, "low": px - .1, "close": px, "volume": 1000.0},
                        index=pd.DatetimeIndex(idx))


def _daily():
    idx = pd.date_range("2026-05-01", "2026-09-30", freq="B", tz="UTC")
    px = 100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, .01, len(idx))))
    return pd.DataFrame({"close": px}, index=idx)


def _signal(direction=1, at=OPEN + timedelta(minutes=30)):
    return Signal("XYZ", "s", at, direction, .7, 100.0, datetime(2026, 9, 25, tzinfo=timezone.utc), .5, .3)


HOLD = ExitPolicy(lambda pos, opened, peak, now: SimpleNamespace(should_exit=False, reason="", peak_pnl_pct=0.0))


def test_market_never_shows_an_unfinished_bar_or_future_news():
    bars = _bars()
    news = [NewsItem(id=str(i), headline="h", summary="", symbols=["XYZ"], created_at=OPEN + timedelta(hours=i))
            for i in range(6)]
    m = ReplayMarket("XYZ", bars, _daily(), {"XYZ": news})
    for pos in (10, 78, 200):
        m.seek(pos)
        assert m.frame().index[-1] + BAR == m.now
    m.seek(30)                                                  # 12:00 ET, 2.5h after the open
    seen = asyncio.run(m.get_news(["XYZ"], lookback_hours=24))
    assert [n.id for n in seen] == ["2", "1", "0"]


def test_volatility_ignores_the_current_day():
    a, b = _daily(), _daily()
    b.loc[b.index >= "2026-09-18", "close"] *= 3
    ivs = []
    for d in (a, b):
        m = ReplayMarket("XYZ", _bars(), d)
        m.seek(78 * 4 + 5)                                      # Friday 2026-09-18
        ivs.append(m.iv())
    assert ivs[0] == ivs[1]


def test_generate_signals_freezes_the_strategy_clock_then_restores_it():
    seen, real = [], (alpaca_auto.datetime, alpaca_auto.time, alpaca_auto._fetch_bars, alpaca_auto.zone_context)

    class Spy:
        async def scan(self, symbol, account, market):
            seen.append((alpaca_auto.datetime.now(timezone.utc), market.now))
            return []

    generate_signals(ReplayMarket("XYZ", _bars(), _daily()), {"spy": Spy()}, every=10)
    assert seen and all(a == b for a, b in seen)
    assert real == (alpaca_auto.datetime, alpaca_auto.time, alpaca_auto._fetch_bars, alpaca_auto.zone_context)


def test_entry_is_after_the_signal_and_costs_are_charged():
    t = simulate(_signal(), _bars(), 0.04, HOLD)
    assert t.entry_at == t.signal.at
    assert t.gross <= 0                                         # flat stock: only time decay
    assert t.pnl < t.gross - COMMISSION_ROUND_TRIP


def test_direction_pays_the_right_way():
    up = _bars(drift=0.02)
    assert simulate(_signal(1), up, 0.02, HOLD).pnl > 0 > simulate(_signal(-1), up, 0.02, HOLD).pnl


def test_one_trade_at_a_time_and_summary():
    bars = _bars()
    sigs = [_signal(at=OPEN + timedelta(minutes=m)) for m in (30, 35, 40)]
    trades = non_overlapping(sigs, lambda s: simulate(s, bars, 0.04, HOLD))
    assert len(trades) == 1
    s = summarize(trades)
    assert s["n"] == 1 and s["win"] == 0 and s["ret"] == pytest.approx(trades[0].pnl / trades[0].cost_basis)


def test_gate_results_need_enough_trades_to_count():
    from app.backtest.harness import summarize_by_strategy

    t = simulate(_signal(), _bars(drift=0.02), 0.02, HOLD)
    winner = lambda n: [SimpleNamespace(signal=SimpleNamespace(strategy="long_directional"), exit_at=t.exit_at,
                                        pnl=t.pnl, cost_basis=t.cost_basis)] * n
    few, many = ({r.strategy: r for r in summarize_by_strategy(winner(n), OPEN, OPEN)} for n in (5, 40))
    assert few["long_directional"].expectancy == 0 < many["long_directional"].expectancy
    assert many["vwap_bounce"].expectancy == 0                  # never traded: not proven


def test_replay_never_runs_strategies_that_read_live_data(monkeypatch):
    from app.backtest import harness, replay

    ran = {}
    monkeypatch.setattr(replay, "generate_signals", lambda market, strategies, **kw: ran.update(strategies) or [])
    monkeypatch.setattr("logging.disable", lambda *a: None)
    assert harness._replay("XYZ", _bars(), _daily()) == []
    assert "long_directional" in ran and not harness._NOT_REPLAYABLE & set(ran)
