"""Alpaca bars: the newest bars are kept when a request hits its limit."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.data.alpaca_provider import AlpacaMarketDataProvider


async def test_bars_request_newest_first_and_return_oldest_first():
    t0 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    newest_first = [
        SimpleNamespace(timestamp=t0 - timedelta(minutes=5 * i), open=1, high=1, low=1,
                        close=100 + i, volume=10, vwap=None)
        for i in range(3)
    ]
    seen = []

    def get_stock_bars(req):
        seen.append(req)
        return SimpleNamespace(data={"AAPL": newest_first})

    provider = object.__new__(AlpacaMarketDataProvider)
    provider._stock_data = SimpleNamespace(get_stock_bars=get_stock_bars)
    provider._feed = "iex"

    bars = await provider.get_bars("AAPL", "5Min", t0 - timedelta(days=20), t0)

    assert seen[0].sort.value == "desc"   # the limit cut keeps the newest bars
    assert [b.timestamp for b in bars] == sorted(b.timestamp for b in bars)
    assert bars[-1].timestamp == t0
