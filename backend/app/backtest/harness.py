"""Per-strategy backtest results for the live-trading gate.

Replays the real strategy and exit code (see `replay.py`) over recent price
history and saves the results `gate.go_live` checks. Run it from a terminal:

    python -m app.backtest.harness SPY QQQ NVDA
"""
from __future__ import annotations

import asyncio
import json
import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ARTIFACT_DIR = Path(__file__).resolve().parent / "artifacts"
ARTIFACT_DIR.mkdir(exist_ok=True)
_SPREAD_PCT = 0.05            # typical bid/ask spread on the watchlist's near-the-money options
_MIN_TRADES = 30              # fewer than this proves nothing
_WARMUP_BARS = 500
_SLICES = 4
# Can't be replayed honestly, so they are reported with 0 trades (not proven):
# insider_buy_signal looks up today's SEC filings, the news strategies need the
# headlines of the day, and the rest are multi-leg structures.
_NOT_REPLAYABLE = frozenset({
    "insider_buy_signal", "news_catalyst", "analyst_upgrade", "bull_call_spread", "bear_put_spread",
    "bull_put_spread", "bear_call_spread", "iron_condor", "iron_butterfly", "calendar_spread",
    "iv_crush_strangle",
})


@dataclass
class BacktestResult:
    strategy: str
    start: str
    end: str
    trades: int
    win_rate: float
    max_drawdown: float       # USD, one contract per trade
    expectancy: float         # average return on cost after spread and commission
    commission_slippage_model: str


async def backtest_enabled_strategies(*symbols: str, days: int = 180) -> list[BacktestResult]:
    """Replay every single-leg strategy. Strategies with too few trades to judge
    get an expectancy of 0, which the live gate treats as a failure."""
    from app.data.alpaca_provider import AlpacaMarketDataProvider

    symbols = symbols or ("SPY", "QQQ", "NVDA")
    provider, end = AlpacaMarketDataProvider(), datetime.now(timezone.utc) - timedelta(minutes=20)
    data = {}
    for s in symbols:
        intraday = await provider.get_bars(s, "5Min", end - timedelta(days=days), end, limit=100_000)
        daily = await provider.get_bars(s, "1Day", end - timedelta(days=days + 200), end, limit=1_000)
        data[s] = (_frame(intraday), _frame(daily))
    # Separate processes: the replay freezes the strategy module's clock, which
    # must never happen inside a process that is also trading.
    loop = asyncio.get_running_loop()
    with ProcessPoolExecutor(4, mp_context=multiprocessing.get_context("spawn")) as pool:
        parts = await asyncio.gather(*(
            loop.run_in_executor(pool, _replay, s, *d, i) for s, d in data.items() for i in range(_SLICES)
        ))
    trades = [t for part in parts for t in part]
    results = summarize_by_strategy(trades, end - timedelta(days=days), end)
    (ARTIFACT_DIR / "backtest_results.json").write_text(json.dumps([asdict(r) for r in results], indent=2))
    return results


def _frame(bars) -> pd.DataFrame:
    rows = [(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in bars]
    return pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "volume"]).set_index("t")


def _replay(symbol: str, intraday: pd.DataFrame, daily: pd.DataFrame, part: int = 0) -> list:
    """Trades from one of `_SLICES` consecutive slices of the price history."""
    import logging

    from app.auto_trade.option_exit import evaluate_option_exit
    from app.backtest.replay import ExitPolicy, ReplayMarket, generate_signals, non_overlapping, simulate
    from app.core.settings import get_settings

    logging.disable(logging.CRITICAL)
    settings = get_settings()

    def decide(position, opened_at, peak, now):
        return evaluate_option_exit(position, opened_at=opened_at, previous_peak_pnl_pct=peak, now=now,
                                    time_exits=settings.option_time_exits_enabled)

    size = len(intraday)
    begin, stop = size * part // _SLICES, size * (part + 1) // _SLICES
    bars = intraday.iloc[max(0, begin - _WARMUP_BARS): stop]
    strategies = {k: v for k, v in _strategies().items() if k not in _NOT_REPLAYABLE}
    signals = generate_signals(ReplayMarket(symbol, bars, daily), strategies, every=3)
    since = intraday.index[begin]          # the warm-up belongs to the previous slice
    signals = [s for s in signals
               if s.at > since and s.confidence >= settings.auto_trade_regular_min_confidence]
    return non_overlapping(signals, lambda s: simulate(s, intraday, _SPREAD_PCT, ExitPolicy(decide)))


def _strategies() -> dict:
    from app.auto_trade.loop import _ENTRY_STRATEGY_ALLOWLIST
    from app.core.settings import get_settings
    from app.strategies import STRATEGY_REGISTRY

    off = {n.strip() for n in get_settings().auto_trade_disabled_strategies.split(",")}
    return {k: v for k, v in STRATEGY_REGISTRY.items() if k in _ENTRY_STRATEGY_ALLOWLIST and k not in off}


def summarize_by_strategy(trades: list, start: datetime, end: datetime) -> list[BacktestResult]:
    out = []
    for name in _strategies():
        mine = sorted((t for t in trades if t.signal.strategy == name), key=lambda t: t.exit_at)
        pnl = np.array([t.pnl for t in mine])
        equity = np.concatenate([[0.0], pnl.cumsum()])
        enough = len(mine) >= _MIN_TRADES
        out.append(BacktestResult(
            strategy=name, start=start.date().isoformat(), end=end.date().isoformat(), trades=len(mine),
            win_rate=round(float((pnl > 0).mean()), 4) if len(mine) else 0.0,
            max_drawdown=round(float((np.maximum.accumulate(equity) - equity).max()), 2),
            expectancy=round(float(np.mean([t.pnl / t.cost_basis for t in mine])), 6) if enough else 0.0,
            commission_slippage_model=f"{_SPREAD_PCT:.0%} bid/ask spread + commission; modeled option prices",
        ))
    return out


if __name__ == "__main__":
    for r in asyncio.run(backtest_enabled_strategies(*sys.argv[1:])):
        print(f"{r.strategy:26s} trades={r.trades:5d} win={r.win_rate:5.1%} avg return={r.expectancy:+.2%}")
