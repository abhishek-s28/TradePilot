"""Alpaca market data provider.

All alpaca-py SDK calls are synchronous. Every call is wrapped with
asyncio.to_thread so the FastAPI event loop never blocks.

Free IEX feed gives 15-min delayed quotes during market hours and real-time
after close. Upgrade ALPACA_DATA_FEED=sip for full NBBO.
"""
from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from alpaca.common.exceptions import APIError

from app.core.http import harden_alpaca_client
from app.core.logging import get_logger
from app.core.settings import get_settings
from app.data.base import MarketDataProvider
from app.models.domain import Bar, NewsItem, OptionContract, OptionRight, Quote

if TYPE_CHECKING:
    pass

log = get_logger(__name__)

_CHAIN_TTL_SECONDS = 25.0
# Chain scope: strikes within ±20% of the stock price, expirations up to 46
# days out (strategies use up to 45 DTE).
_CHAIN_STRIKE_BAND = 0.20
_CHAIN_MAX_DAYS = 46
_CHAIN_MAX_PAGES = 5

_TF_MAP = {
    "1m":  ("Minute", 1),
    "5m":  ("Minute", 5),
    "15m": ("Minute", 15),
    "30m": ("Minute", 30),
    "1h":  ("Hour",   1),
    "4h":  ("Hour",   4),
    "1d":  ("Day",    1),
    "1w":  ("Week",   1),
    # legacy keys kept for backwards compat
    "1Min":  ("Minute", 1),
    "5Min":  ("Minute", 5),
    "15Min": ("Minute", 15),
    "1H":    ("Hour",   1),
    "1Day":  ("Day",    1),
}


def _alpaca_timeframe(tf_str: str):
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    unit_str, amount = _TF_MAP.get(tf_str, ("Day", 1))
    unit = {
        "Minute": TimeFrameUnit.Minute,
        "Hour":   TimeFrameUnit.Hour,
        "Day":    TimeFrameUnit.Day,
        "Week":   TimeFrameUnit.Week,
    }[unit_str]
    return TimeFrame(amount, unit)


class AlpacaMarketDataProvider(MarketDataProvider):
    name = "alpaca"

    def __init__(self) -> None:
        s = get_settings()
        s.validate_alpaca_credentials()
        self._key    = s.alpaca_api_key.get_secret_value()
        self._secret = s.alpaca_api_secret.get_secret_value()
        self._feed   = s.alpaca_data_feed
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.historical.option import OptionHistoricalDataClient
        from alpaca.trading.client import TradingClient

        self._stock_data  = StockHistoricalDataClient(self._key, self._secret)
        self._option_data = OptionHistoricalDataClient(self._key, self._secret)
        self._news        = None
        self._trading     = TradingClient(
            self._key,
            self._secret,
            paper=True,
            url_override="https://paper-api.alpaca.markets",
        )
        for client in (self._stock_data, self._option_data, self._trading):
            harden_alpaca_client(client)

    async def connect(self) -> None:
        # Verify creds on startup
        try:
            await asyncio.to_thread(self._trading.get_account)
        except APIError as exc:
            text = str(exc).lower()
            if "403" in text or "401" in text or "forbidden" in text:
                raise RuntimeError(
                    "Alpaca authentication failed for market data/account clock. "
                    "Check ALPACA_API_KEY and ALPACA_API_SECRET."
                ) from exc
            raise
        log.info("alpaca.connected", feed=self._feed)

    async def disconnect(self) -> None:
        log.info("alpaca.disconnected")

    async def is_market_open(self) -> bool:
        clock = await asyncio.to_thread(self._trading.get_clock)
        return bool(clock.is_open)

    async def get_market_clock(self) -> dict:
        clock = await asyncio.to_thread(self._trading.get_clock)
        return {
            "is_open":    bool(clock.is_open),
            "timestamp":  _iso(clock.timestamp),
            "next_open":  _iso(clock.next_open),
            "next_close": _iso(clock.next_close),
        }

    # ── quotes ────────────────────────────────────────────────────────────

    async def get_quote(self, symbol: str) -> Quote:
        from alpaca.data.requests import StockLatestQuoteRequest, StockLatestTradeRequest

        q_req = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=self._feed)
        t_req = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=self._feed)

        q_resp, t_resp = await asyncio.gather(
            asyncio.to_thread(self._stock_data.get_stock_latest_quote, q_req),
            asyncio.to_thread(self._stock_data.get_stock_latest_trade, t_req),
        )
        q = q_resp[symbol]
        t = t_resp.get(symbol)
        last = float(t.price) if t and t.price else float(q.bid_price or q.ask_price or 0)
        return Quote(
            symbol=symbol,
            bid=float(q.bid_price or 0),
            ask=float(q.ask_price or 0),
            last=last,
            bid_size=int(q.bid_size or 0),
            ask_size=int(q.ask_size or 0),
            timestamp=_ensure_tz(q.timestamp),
        )

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        from alpaca.data.requests import StockLatestQuoteRequest, StockLatestTradeRequest

        q_req = StockLatestQuoteRequest(symbol_or_symbols=symbols, feed=self._feed)
        t_req = StockLatestTradeRequest(symbol_or_symbols=symbols, feed=self._feed)
        q_resp, t_resp = await asyncio.gather(
            asyncio.to_thread(self._stock_data.get_stock_latest_quote, q_req),
            asyncio.to_thread(self._stock_data.get_stock_latest_trade, t_req),
        )
        out: dict[str, Quote] = {}
        for sym, q in q_resp.items():
            t    = t_resp.get(sym)
            last = float(t.price) if t and t.price else float(q.bid_price or q.ask_price or 0)
            out[sym] = Quote(
                symbol=sym,
                bid=float(q.bid_price or 0),
                ask=float(q.ask_price or 0),
                last=last,
                bid_size=int(q.bid_size or 0),
                ask_size=int(q.ask_size or 0),
                timestamp=_ensure_tz(q.timestamp),
            )
        return out

    # ── bars ──────────────────────────────────────────────────────────────

    async def get_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 500,
    ) -> list[Bar]:
        from alpaca.common.enums import Sort
        from alpaca.data.requests import StockBarsRequest

        # Newest first, then reversed: with ascending order the `limit` cut
        # kept the OLDEST bars, so a 20-day 5-minute request ended ~13 days
        # ago and every strategy computed its signals on stale prices.
        tf  = _alpaca_timeframe(timeframe)
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=tf,
            start=start,
            end=end,
            limit=limit,
            feed=self._feed,
            sort=Sort.DESC,
        )
        resp = await asyncio.to_thread(self._stock_data.get_stock_bars, req)
        bars: list[Bar] = []
        for b in resp.data.get(symbol, []):
            bars.append(Bar(
                symbol=symbol,
                timestamp=_ensure_tz(b.timestamp),
                open=float(b.open),
                high=float(b.high),
                low=float(b.low),
                close=float(b.close),
                volume=int(b.volume),
                vwap=float(b.vwap) if b.vwap else None,
            ))
        bars.sort(key=lambda b: b.timestamp)
        return bars

    async def get_bars_latest(
        self,
        symbol: str,
        timeframe: str = "1d",
        limit: int = 300,
    ) -> list[Bar]:
        """Convenience: fetch the last `limit` bars ending now."""
        now   = datetime.now(timezone.utc)
        unit, amount = _TF_MAP.get(timeframe, ("Day", 1))
        # look back far enough to guarantee `limit` bars
        day_mult = {"Minute": 1, "Hour": 1, "Day": 1, "Week": 7}[unit]
        lookback = max(limit * amount * day_mult + 10, 365)
        start = now - timedelta(days=lookback)
        bars  = await self.get_bars(symbol, timeframe, start, now, limit=limit)
        return bars[-limit:]

    # ── options ───────────────────────────────────────────────────────────

    async def get_options_chain(
        self,
        underlying: str,
        expiration: datetime | None = None,
        spot: float = 0.0,
    ) -> list[OptionContract]:
        # Several strategies request the same chain for the same symbol within
        # one scan cycle. OptionContract is frozen, so sharing results is safe.
        key = (underlying, expiration.date() if expiration else None, round(spot, 2))
        cache = self.__dict__.setdefault("_chain_cache", {})
        hit = cache.get(key)
        now_mono = time.monotonic()
        if hit and now_mono - hit[0] < _CHAIN_TTL_SECONDS:
            return list(hit[1])
        out = await self._fetch_options_chain(underlying, expiration, spot)
        cache[key] = (now_mono, out)
        if len(cache) > 500:
            for k, (ts, _) in list(cache.items()):
                if now_mono - ts >= _CHAIN_TTL_SECONDS:
                    del cache[k]
        return list(out)

    async def _fetch_options_chain(
        self,
        underlying: str,
        expiration: datetime | None,
        spot: float,
    ) -> list[OptionContract]:
        from alpaca.data.requests import OptionChainRequest
        from alpaca.trading.requests import GetOptionContractsRequest

        # Strategies pick strikes by delta, and delta needs the stock price.
        # The price also bounds which strikes are worth fetching.
        if spot <= 0:
            spot = await self._underlying_price(underlying)
        band: dict = {}
        if spot > 0:
            band = {
                "strike_price_gte": str(round(spot * (1 - _CHAIN_STRIKE_BAND), 2)),
                "strike_price_lte": str(round(spot * (1 + _CHAIN_STRIKE_BAND), 2)),
            }

        now_utc = datetime.now(timezone.utc)
        if expiration:
            exp_lo = exp_hi = expiration.date()
        else:
            exp_lo, exp_hi = now_utc.date(), now_utc.date() + timedelta(days=_CHAIN_MAX_DAYS)

        # Every page: Alpaca returns 100 contracts by default, lowest strikes
        # first, which used to drop most puts and every strike near the price.
        contracts = []
        page_token = None
        for _ in range(_CHAIN_MAX_PAGES):
            req = GetOptionContractsRequest(
                underlying_symbols=[underlying],
                status="active",
                expiration_date_gte=exp_lo,
                expiration_date_lte=exp_hi,
                limit=10000,
                page_token=page_token,
                **band,
            )
            result = await asyncio.to_thread(self._trading.get_option_contracts, req)
            contracts.extend(result.option_contracts or [])
            page_token = getattr(result, "next_page_token", None)
            if not page_token:
                break
        if not expiration:
            contracts = _weekly_expirations_only(contracts)

        # One snapshot request per expiration returns quotes (and Greeks
        # when Alpaca has them) for the whole strike range.
        async def _snapshots(exp_date):
            req = OptionChainRequest(
                underlying_symbol=underlying,
                expiration_date=exp_date,
                **band,
            )
            try:
                return await asyncio.to_thread(self._option_data.get_option_chain, req) or {}
            except Exception as exc:
                log.warning("options_chain.quotes_unavailable", symbol=underlying,
                            expiration=str(exp_date), error=str(exc))
                return {}

        snapshots: dict = {}
        for result in await asyncio.gather(*(_snapshots(d) for d in sorted({c.expiration_date for c in contracts}))):
            snapshots.update(result)

        out: list[OptionContract] = []
        for c in contracts:
            snap = snapshots.get(c.symbol)
            q = getattr(snap, "latest_quote", None)
            bid = float(q.bid_price) if q and getattr(q, "bid_price", None) else 0.0
            ask = float(q.ask_price) if q and getattr(q, "ask_price", None) else 0.0

            right  = OptionRight.CALL if c.type == "call" else OptionRight.PUT
            strike = float(c.strike_price)
            expiry = datetime.combine(
                c.expiration_date, datetime.min.time(), tzinfo=timezone.utc
            )

            # No quote → leave bid/ask at 0 so strategies skip the contract.
            # (Model-estimated prices used to fill the gap and became limit
            # prices for orders that never filled.)

            greeks = getattr(snap, "greeks", None)
            delta = getattr(greeks, "delta", None)
            if delta is None and spot > 0:
                mid = (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0
                delta = _estimate_delta(spot, strike, _years_to_expiry(expiry, now_utc), right, mid)

            # implied_volatility is deliberately left unset: several premium-
            # selling strategies (one sells naked strangles) gate on it and
            # have never traded; filling it in would switch them on.
            out.append(OptionContract(
                symbol=c.symbol,
                underlying=underlying,
                expiration=expiry,
                strike=strike,
                right=right,
                bid=bid,
                ask=ask,
                last=(bid + ask) / 2 if bid > 0 and ask > 0 else 0.0,
                open_interest=int(c.open_interest or 0),
                delta=float(delta) if delta is not None else None,
            ))
        return out

    async def _underlying_price(self, symbol: str) -> float:
        """Stock price for delta: quote midpoint, else last trade; 0 if unknown
        (contracts then carry no delta and strategies skip them)."""
        try:
            q = await self.get_quote(symbol)
        except Exception as exc:
            log.warning("options_chain.spot_unavailable", symbol=symbol, error=str(exc))
            return 0.0
        if q.bid > 0 and q.ask > 0:
            return (q.bid + q.ask) / 2
        return q.last if q.last > 0 else 0.0

    async def get_option_quote(self, occ_symbol: str) -> OptionContract:
        from alpaca.data.requests import OptionLatestQuoteRequest

        req  = OptionLatestQuoteRequest(symbol_or_symbols=occ_symbol)
        try:
            resp = await asyncio.to_thread(
                self._option_data.get_option_latest_quote, req
            )
            q = resp[occ_symbol]
            bid = float(q.bid_price or 0)
            ask = float(q.ask_price or 0)
        except Exception:
            bid = ask = 0.0

        from app.data.mock_provider import MockMarketDataProvider
        under, exp, right, strike = MockMarketDataProvider._parse_occ(occ_symbol)

        # Missing quote stays 0/0: callers must treat it as "no market",
        # never as a price.

        return OptionContract(
            symbol=occ_symbol, underlying=under, expiration=exp,
            strike=strike, right=right,
            bid=bid, ask=ask, last=(bid + ask) / 2 if bid > 0 and ask > 0 else 0.0,
        )

    async def get_news(
        self,
        symbols: list[str] | None = None,
        *,
        lookback_hours: float = 6.0,
        limit: int = 20,
    ) -> list[NewsItem]:
        from alpaca.data.historical.news import NewsClient
        from alpaca.data.requests import NewsRequest

        if self._news is None:
            self._news = NewsClient(self._key, self._secret)
            harden_alpaca_client(self._news)

        start = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
        req = NewsRequest(
            symbols=",".join(symbols) if symbols else None,
            start=start,
            limit=limit,
            sort="desc",
            exclude_contentless=True,
        )
        try:
            resp = await asyncio.to_thread(self._news.get_news, req)
        except Exception as exc:  # noqa: BLE001
            log.warning("alpaca.news_fetch_failed", error=str(exc), symbols=symbols)
            return []

        items = resp.data.get("news", []) if isinstance(resp.data, dict) else (resp.data or [])
        out: list[NewsItem] = []
        for n in items:
            out.append(
                NewsItem(
                    id=str(getattr(n, "id", "")),
                    headline=getattr(n, "headline", "") or "",
                    summary=getattr(n, "summary", "") or "",
                    source=getattr(n, "source", "") or "",
                    url=getattr(n, "url", "") or "",
                    symbols=list(getattr(n, "symbols", []) or []),
                    created_at=_ensure_tz(getattr(n, "created_at", None) or datetime.now(timezone.utc)),
                )
            )
        return out


# ── helpers ───────────────────────────────────────────────────────────────

def _ensure_tz(dt: datetime) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _iso(value) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _weekly_expirations_only(contracts: list) -> list:
    """Keep each calendar week's last expiration: the regular weekly (Friday,
    or Thursday in a holiday week), dropping the daily expirations that
    index ETFs list, so the chain doesn't balloon to every trading day."""
    last_in_week: dict = {}
    for c in contracts:
        week = c.expiration_date.isocalendar()[:2]
        if week not in last_in_week or c.expiration_date > last_in_week[week]:
            last_in_week[week] = c.expiration_date
    keep = set(last_in_week.values())
    return [c for c in contracts if c.expiration_date in keep]


def _norm_cdf(x: float) -> float:
    """Abramowitz & Stegun approximation of the standard normal CDF."""
    t = 1.0 / (1.0 + 0.2316419 * abs(x))
    poly = t * (0.319381530 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))))
    pdf  = math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)
    result = 1.0 - pdf * poly
    return result if x >= 0 else 1.0 - result


def _estimate_option_price(
    spot: float,
    strike: float,
    dte: int,
    right: OptionRight,
    iv: float = 0.35,
    r: float = 0.05,
) -> tuple[float, float]:
    """Black-Scholes synthetic bid/ask for paper-trading when live quotes absent."""
    if spot <= 0:
        intrinsic = 0.05
        return (round(intrinsic * 0.90, 2), round(intrinsic * 1.10 + 0.05, 2))
    if dte <= 0:
        intrinsic = max(0.01, (spot - strike) if right == OptionRight.CALL else (strike - spot))
        return (round(intrinsic * 0.90, 2), round(intrinsic * 1.10, 2))
    try:
        T  = dte / 252.0
        d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
        d2 = d1 - iv * math.sqrt(T)
        disc = math.exp(-r * T)
        if right == OptionRight.CALL:
            price = spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
        else:
            price = strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        price = max(0.05, round(price, 2))
        half_spread = max(0.05, round(price * 0.04, 2))  # ~8% synthetic spread
        return (round(price - half_spread, 2), round(price + half_spread, 2))
    except (ValueError, ZeroDivisionError):
        fallback = max(0.05, round(spot * 0.02, 2))
        return (round(fallback * 0.90, 2), round(fallback * 1.10, 2))


_RISK_FREE_RATE = 0.04
_DEFAULT_IV = 0.35


def _years_to_expiry(expiry: datetime, now: datetime) -> float:
    """Calendar time to the 4pm ET close on expiration day, in years.

    20:00 UTC is the close during daylight time (21:00 in winter); the
    hour's difference barely moves delta. Floored at one hour so 0DTE
    contracts still get a delta.
    """
    close = expiry.replace(hour=20, minute=0, second=0, microsecond=0)
    return max((close - now).total_seconds(), 3600.0) / (365.0 * 86400.0)


def _bs_price(spot: float, strike: float, T: float, right: OptionRight, iv: float,
              r: float = _RISK_FREE_RATE) -> float:
    sqrt_t = math.sqrt(T)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * T) / (iv * sqrt_t)
    d2 = d1 - iv * sqrt_t
    disc = math.exp(-r * T)
    if right == OptionRight.CALL:
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _implied_vol(price: float, spot: float, strike: float, T: float,
                 right: OptionRight, r: float = _RISK_FREE_RATE) -> float | None:
    """Black-Scholes implied volatility by bisection; None if the price is
    outside what any volatility from 1% to 500% can produce (e.g. a stale
    quote below intrinsic value)."""
    if price <= 0 or spot <= 0 or strike <= 0 or T <= 0:
        return None
    lo, hi = 0.01, 5.0
    try:
        if not (_bs_price(spot, strike, T, right, lo, r) <= price <= _bs_price(spot, strike, T, right, hi, r)):
            return None
        for _ in range(60):
            mid = (lo + hi) / 2
            if _bs_price(spot, strike, T, right, mid, r) < price:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _estimate_delta(
    spot: float,
    strike: float,
    T: float,
    right: OptionRight,
    price: float = 0.0,
    r: float = _RISK_FREE_RATE,
) -> float | None:
    """Black-Scholes delta, using the volatility implied by the contract's own
    price when it has one (falls back to a flat 35%). T is in years."""
    if spot <= 0 or strike <= 0 or T <= 0:
        return None
    iv = _implied_vol(price, spot, strike, T, right, r) or _DEFAULT_IV
    try:
        d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
        delta = _norm_cdf(d1) if right == OptionRight.CALL else _norm_cdf(d1) - 1.0
        return round(delta, 4)
    except (ValueError, ZeroDivisionError):
        return None
