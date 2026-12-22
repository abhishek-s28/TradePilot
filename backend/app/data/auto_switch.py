"""Market data that moves to IBKR once the account gets real-time data.

IBKR sends 15-minute delayed quotes until the account subscribes to US
stock and option (OPRA) market data. Trading on those would set limit
prices from stale quotes, so this provider serves every call from the
fallback (Alpaca) until IBKR reports real-time data for both a stock and an
option, then routes everything to IBKR. It re-checks every few minutes and
drops back to the fallback whenever IB Gateway is unreachable (e.g. during
IBKR's nightly restart) or the data turns delayed again.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from app.core.logging import get_logger
from app.data.base import MarketDataProvider
from app.models.domain import Bar, NewsItem, OptionContract, Quote

log = get_logger(__name__)

_FIRST_CHECK_SECONDS = 45.0


class AutoSwitchMarketDataProvider(MarketDataProvider):
    supplies_implied_volatility = False

    def __init__(self, ibkr: Any, fallback: MarketDataProvider, check_seconds: float = 300.0) -> None:
        self._ibkr = ibkr
        self._fallback = fallback
        self._check_seconds = check_seconds
        self._use_ibkr = False
        self._announced = False
        self._checked_at: float | None = None
        self._refresh_task: asyncio.Task | None = None
        self.last_check: dict = {"realtime": None, "reason": "not checked yet"}

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._ibkr.name if self._use_ibkr else self._fallback.name

    @property
    def using_ibkr(self) -> bool:
        return self._use_ibkr

    # ── switching ─────────────────────────────────────────────────────────

    async def connect(self) -> None:
        await self._fallback.connect()
        try:
            await asyncio.wait_for(self.refresh(), _FIRST_CHECK_SECONDS)
        except asyncio.TimeoutError:
            self._set(False, "ibkr_check_timed_out")

    async def disconnect(self) -> None:
        for p in (self._ibkr, self._fallback):
            try:
                await p.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def _source(self) -> MarketDataProvider:
        # Re-check in the background: a stuck Gateway must not stall data calls.
        due = self._checked_at is None or time.monotonic() - self._checked_at >= self._check_seconds
        if due and (self._refresh_task is None or self._refresh_task.done()):
            self._checked_at = time.monotonic()
            self._refresh_task = asyncio.create_task(self.refresh())
        return self._ibkr if self._use_ibkr else self._fallback

    async def refresh(self) -> None:
        """Check IBKR now and switch source if needed."""
        self._checked_at = time.monotonic()
        try:
            if not self._ibkr.is_connected():
                await self._ibkr.connect()
            realtime = await self._ibkr.data_is_realtime()
            reason = {True: "ibkr_realtime", False: "ibkr_data_delayed", None: "no_quotes_to_judge"}[realtime]
        except Exception as exc:  # noqa: BLE001 - IBKR down means use the fallback
            realtime, reason = False, f"ibkr_unavailable: {exc}"
        self.last_check = {"realtime": realtime, "reason": reason}
        if realtime is None:
            return   # e.g. weekend: keep whatever we were using
        self._set(realtime, reason)

    def _set(self, use_ibkr: bool, reason: str) -> None:
        if use_ibkr != self._use_ibkr or not self._announced:
            log.info("data_provider.source", source="ibkr" if use_ibkr else self._fallback.name, reason=reason)
            self._announced = True
        self._use_ibkr = use_ibkr

    async def _call(self, method: str, *args, **kwargs):
        source = await self._source()
        try:
            return await getattr(source, method)(*args, **kwargs)
        except Exception as exc:
            if source is not self._ibkr:
                raise
            log.warning("data_provider.ibkr_call_failed", method=method, error=str(exc))
            if not self._ibkr.is_connected():
                self._set(False, f"ibkr_disconnected: {exc}")
            return await getattr(self._fallback, method)(*args, **kwargs)

    # ── MarketDataProvider ────────────────────────────────────────────────

    async def is_market_open(self) -> bool:
        return await self._call("is_market_open")

    async def get_market_clock(self) -> dict:
        return await self._call("get_market_clock")

    async def get_quote(self, symbol: str) -> Quote:
        return await self._call("get_quote", symbol)

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        return await self._call("get_quotes", symbols)

    async def get_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime, **kwargs) -> list[Bar]:
        return await self._call("get_bars", symbol, timeframe, start, end, **kwargs)

    async def get_bars_latest(self, symbol: str, timeframe: str = "1d", limit: int = 300) -> list[Bar]:
        return await self._call("get_bars_latest", symbol, timeframe=timeframe, limit=limit)

    async def get_options_chain(self, underlying: str, expiration: datetime | None = None, *args, **kwargs) -> list[OptionContract]:
        return await self._call("get_options_chain", underlying, expiration, *args, **kwargs)

    async def get_option_quote(self, occ_symbol: str) -> OptionContract:
        return await self._call("get_option_quote", occ_symbol)

    async def get_news(self, symbols: list[str] | None = None, **kwargs) -> list[NewsItem]:
        return await self._call("get_news", symbols, **kwargs)
