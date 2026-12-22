"""Interactive Brokers market data, through IB Gateway / TWS (ib_async).

Uses its own API connection (IBKR_DATA_CLIENT_ID) so data requests never
queue behind order traffic. Market data type 3 is requested: IBKR then
sends real-time data for whatever the account subscribes to and 15-minute
delayed data for the rest. `data_is_realtime()` reports which one this
account actually gets; the auto-switching provider only routes the bot's
data here once it is real-time.

Option chains: TWS has no bulk option-quote call, so a chain is built from
per-expiration contract lists (cached for the day) and streamed quotes,
limited to the strikes nearest the stock price and to the expirations a
strategy asks for (min_dte..max_dte).
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.core.settings import get_settings
from app.data.base import MarketDataProvider
from app.data.option_math import _estimate_delta, _years_to_expiry, weekly_expiries
from app.models.domain import Bar, NewsItem, OptionContract, OptionRight, Quote

log = get_logger(__name__)

_REQUEST_TIMEOUT_SECONDS = 20.0
# Chains are for picking strikes; every order is re-quoted fresh by the quote
# guard before it is sent, so screening data can be a minute old.
_CHAIN_TTL_SECONDS = 60.0
_SPOT_TTL_SECONDS = 30.0
_CHAIN_MAX_DAYS = 46
_STRIKES_EACH_SIDE = 30          # per right, per expiration
_STREAM_BATCH = 90               # paper accounts get 100 market data lines
_STREAM_DEADLINE_SECONDS = 3.0
_STREAM_SETTLE_SECONDS = 0.75    # stop early once nothing new arrives
_STOCK_DEADLINE_SECONDS = 4.0
_EXPIRATIONS_TTL_SECONDS = 6 * 3600.0
_CONTRACTS_TTL_SECONDS = 12 * 3600.0
_HOURS_TTL_SECONDS = 3600.0
_BARS_TTL_SECONDS = 20.0         # IBKR rejects identical history requests <15s apart
_NEWS_PROVIDERS_FALLBACK = "BRFG+BRFUPDN+DJNL"   # free API news feeds
_DELAYED_TYPES = {3, 4}

_BAR_SIZES = {
    "1Min": "1 min", "5Min": "5 mins", "15Min": "15 mins", "30Min": "30 mins",
    "1Hour": "1 hour", "4Hour": "4 hours", "1Day": "1 day", "1Week": "1 week",
    "1m": "1 min", "5m": "5 mins", "15m": "15 mins", "30m": "30 mins",
    "1h": "1 hour", "4h": "4 hours", "1d": "1 day", "1w": "1 week",
}
_NEWS_META = re.compile(r"^\{[^}]*\}\s*")


async def _timed(awaitable, what: str, seconds: float = _REQUEST_TIMEOUT_SECONDS):
    try:
        return await asyncio.wait_for(awaitable, seconds)
    except asyncio.TimeoutError as exc:
        raise TimeoutError(f"IBKR {what} timed out after {seconds:.0f}s") from exc


def _px(value: Any) -> float:
    """Price field → float, with IBKR's NaN / -1 'no value' markers as 0."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def _has_two_sided(t: Any) -> bool:
    return _px(t.bid) > 0 and _px(t.ask) > 0


def _option_ready(t: Any) -> bool:
    return _has_two_sided(t) and getattr(t, "modelGreeks", None) is not None


def _stock_ready(t: Any) -> bool:
    return _has_two_sided(t) or _px(t.last) > 0


class IBKRMarketDataProvider(MarketDataProvider):
    name = "ibkr"
    # Chains carry no implied volatility on purpose: premium-selling
    # strategies (one sells naked strangles) gate on it and are kept dormant.
    supplies_implied_volatility = False

    def __init__(self, ib: Any = None, client_id: int | None = None) -> None:
        s = get_settings()
        self._host = s.ibkr_host
        self._port = s.ibkr_port
        self._client_id = client_id if client_id is not None else s.ibkr_data_client_id
        self._ib = ib
        self._lines = asyncio.Lock()   # one streaming batch at a time
        self._stocks: dict[str, Any] = {}
        self._direct: dict[str, Any] = {}
        self._spots: dict[str, tuple[float, float]] = {}
        self._options: dict[str, Any] = {}
        self._expirations: dict[str, tuple[float, list[date]]] = {}
        self._expiry_contracts: dict[tuple[str, date], tuple[float, list[Any]]] = {}
        self._chain_cache: dict[tuple[str, date], tuple[float, list[OptionContract]]] = {}
        self._bars_cache: dict[tuple, tuple[float, list[Bar]]] = {}
        self._hours: tuple[float, list[tuple[datetime, datetime]]] | None = None
        self._news_codes: str | None = None

    # ── connection ────────────────────────────────────────────────────────

    def is_connected(self) -> bool:
        return self._ib is not None and self._ib.isConnected()

    async def connect(self) -> None:
        if self._ib is None:
            from ib_async import IB

            self._ib = IB()
        if not self._ib.isConnected():
            try:
                await self._ib.connectAsync(
                    self._host, self._port, clientId=self._client_id, timeout=15, readonly=True,
                )
            except Exception as exc:
                raise ConnectionError(
                    f"IBKR market data: can't reach IB Gateway at {self._host}:{self._port} "
                    f"(client id {self._client_id}): {exc}"
                ) from exc
        # 3 = real-time where the account subscribes, delayed elsewhere.
        self._ib.reqMarketDataType(3)
        log.info("ibkr_data.connected", port=self._port, client_id=self._client_id)

    async def disconnect(self) -> None:
        if self.is_connected():
            self._ib.disconnect()

    def _require(self) -> Any:
        if not self.is_connected():
            raise ConnectionError("IBKR market data: not connected to IB Gateway")
        return self._ib

    # ── real-time check ───────────────────────────────────────────────────

    async def data_is_realtime(self) -> bool | None:
        """True if both US stock and US option quotes arrive real-time,
        False if either is delayed, None if it can't tell (no quotes came
        back at all, e.g. on a weekend)."""
        [stock] = await self._stream([await self._stock("SPY")], _stock_ready, _STOCK_DEADLINE_SECONDS)
        stock_rt = _realtime_of(stock, _stock_ready)
        if stock_rt is False:
            return False
        spot = _px(stock.last) or _mid(stock) or _px(stock.close)
        probe = await self._atm_probe("SPY", spot) if spot else None
        if probe is None:
            return None
        [opt] = await self._stream([probe], _has_two_sided, _STOCK_DEADLINE_SECONDS)
        option_rt = _realtime_of(opt, _has_two_sided)
        if option_rt is False:
            return False
        return True if (stock_rt and option_rt) else None

    async def _atm_probe(self, symbol: str, spot: float) -> Any | None:
        today = datetime.now(timezone.utc).date()
        for exp in (await self._expiration_dates(symbol))[:3]:
            if exp < today:
                continue
            contracts = await self._contracts_for_expiry(symbol, exp)
            calls = [c for c in contracts if c.right.startswith("C")]
            if calls:
                return min(calls, key=lambda c: abs(c.strike - spot))
        return None

    # ── quotes ────────────────────────────────────────────────────────────

    async def get_quote(self, symbol: str) -> Quote:
        quotes = await self.get_quotes([symbol])
        if symbol not in quotes:
            raise LookupError(f"IBKR: no quote for {symbol}")
        return quotes[symbol]

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        contracts = [await self._stock(s) for s in symbols]
        tickers = await self._stream(contracts, _stock_ready, _STOCK_DEADLINE_SECONDS)
        # Some symbols (e.g. TSLA) return nothing via SMART on delayed data
        # but do on their primary exchange: retry those once there.
        empty = [i for i, t in enumerate(tickers) if not _stock_ready(t)]
        if empty:
            direct = [await self._direct_stock(symbols[i]) for i in empty]
            for i, t in zip(empty, await self._stream(direct, _stock_ready, _STOCK_DEADLINE_SECONDS)):
                tickers[i] = t
        out: dict[str, Quote] = {}
        now = datetime.now(timezone.utc)
        for sym, t in zip(symbols, tickers):
            bid, ask, last = _px(t.bid), _px(t.ask), _px(t.last)
            last = last or ((bid + ask) / 2 if bid and ask else _px(t.close))
            if not (bid or ask or last):
                continue
            out[sym] = Quote(
                symbol=sym, bid=bid, ask=ask, last=last,
                bid_size=int(_px(t.bidSize)), ask_size=int(_px(t.askSize)),
                timestamp=t.time or now,
            )
            self._spots[sym] = (time.monotonic(), out[sym].mid)
        return out

    async def _spot(self, symbol: str) -> float:
        hit = self._spots.get(symbol)
        if hit and time.monotonic() - hit[0] < _SPOT_TTL_SECONDS:
            return hit[1]
        return (await self.get_quote(symbol)).mid

    # ── bars ──────────────────────────────────────────────────────────────

    async def get_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 500,
    ) -> list[Bar]:
        bar_size = _BAR_SIZES.get(timeframe)
        if bar_size is None:
            raise ValueError(f"IBKR: unsupported timeframe {timeframe!r}")
        now = datetime.now(timezone.utc)
        end_dt = "" if (now - end).total_seconds() < 120 else end.astimezone(timezone.utc)
        days = max(1, math.ceil((end - start).total_seconds() / 86400))
        duration = f"{math.ceil(days / 365)} Y" if days > 365 else f"{days} D"

        key = (symbol, bar_size, duration, str(end_dt))
        hit = self._bars_cache.get(key)
        if hit and time.monotonic() - hit[0] < _BARS_TTL_SECONDS:
            bars = hit[1]
        else:
            ib = self._require()
            raw = await _timed(
                ib.reqHistoricalDataAsync(
                    await self._stock(symbol), end_dt, duration, bar_size, "TRADES",
                    # Like the Alpaca feed: daily bars cover 9:30-4 only (the dip
                    # signals need that high and low), shorter bars all hours.
                    bar_size in ("1 day", "1 week"),
                    2,       # UTC timestamps
                ),
                f"{symbol} {bar_size} bars",
                45.0,
            )
            bars = [_bar(symbol, b) for b in raw or []]
            self._bars_cache[key] = (time.monotonic(), bars)
        bars = [b for b in bars if start <= b.timestamp <= end]
        return bars[-limit:] if limit else bars

    async def get_bars_latest(self, symbol: str, timeframe: str = "1d", limit: int = 300) -> list[Bar]:
        now = datetime.now(timezone.utc)
        intraday = _BAR_SIZES.get(timeframe, "1 day") not in ("1 day", "1 week")
        start = now - timedelta(days=20 if intraday else max(limit * 2, 365))
        return await self.get_bars(symbol, timeframe, start, now, limit=limit)

    # ── options ───────────────────────────────────────────────────────────

    async def get_options_chain(
        self,
        underlying: str,
        expiration: datetime | None = None,
        spot: float = 0.0,
        *,
        min_dte: int | None = None,
        max_dte: int | None = None,
    ) -> list[OptionContract]:
        if spot <= 0:
            try:
                spot = await self._spot(underlying)
            except Exception as exc:  # noqa: BLE001 - no price → no strikes to pick
                log.warning("ibkr_data.chain_spot_unavailable", symbol=underlying, error=str(exc))
                return []
        if spot <= 0:
            return []

        today = datetime.now(timezone.utc).date()
        if expiration is not None:
            expiries = [expiration.date()]
        else:
            lo = today + timedelta(days=max(0, min_dte or 0))
            hi = today + timedelta(days=min(_CHAIN_MAX_DAYS, max_dte if max_dte is not None else _CHAIN_MAX_DAYS))
            dates = [d for d in await self._expiration_dates(underlying) if lo <= d <= hi]
            keep = weekly_expiries(dates)
            expiries = sorted(d for d in dates if d in keep)

        out: list[OptionContract] = []
        now_mono = time.monotonic()
        missing: list[date] = []
        for exp in expiries:
            hit = self._chain_cache.get((underlying, exp))
            if hit and now_mono - hit[0] < _CHAIN_TTL_SECONDS:
                out.extend(hit[1])
            else:
                missing.append(exp)

        picks: list[tuple[date, Any]] = []
        lists = await asyncio.gather(*(self._contracts_for_expiry(underlying, exp) for exp in missing))
        for exp, contracts in zip(missing, lists):
            for right in ("C", "P"):
                side = [c for c in contracts if c.right.startswith(right)]
                side.sort(key=lambda c: abs(c.strike - spot))
                picks.extend((exp, c) for c in side[: _STRIKES_EACH_SIDE * 2])

        if picks:
            tickers = await self._stream([c for _, c in picks], _option_ready, _STREAM_DEADLINE_SECONDS, "101")
            now_utc = datetime.now(timezone.utc)
            fresh: dict[date, list[OptionContract]] = {exp: [] for exp in missing}
            for (exp, contract), t in zip(picks, tickers):
                fresh[exp].append(_option_from(contract, t, spot, now_utc))
            stamp = time.monotonic()
            for exp, items in fresh.items():
                self._chain_cache[(underlying, exp)] = (stamp, items)
                out.extend(items)
        return out

    async def get_option_quote(self, occ_symbol: str) -> OptionContract:
        from app.brokers.ibkr_broker import parse_occ

        parts = parse_occ(occ_symbol)
        if parts is None:
            raise ValueError(f"not an OCC option symbol: {occ_symbol}")
        contract = self._options.get(occ_symbol)
        if contract is None:
            exp = datetime.strptime(parts.expiry, "%Y%m%d").date()
            for c in await self._contracts_for_expiry(parts.root, exp):
                if c.right.startswith(parts.right) and abs(c.strike - parts.strike) < 1e-6:
                    contract = c
                    break
        if contract is None:
            raise LookupError(f"IBKR: no option contract {occ_symbol}")
        [t] = await self._stream([contract], _option_ready, _STREAM_DEADLINE_SECONDS)
        greeks = getattr(t, "modelGreeks", None)
        spot = _px(getattr(greeks, "undPrice", None))
        return _option_from(contract, t, spot, datetime.now(timezone.utc), symbol=occ_symbol)

    # ── news ──────────────────────────────────────────────────────────────

    async def get_news(
        self,
        symbols: list[str] | None = None,
        *,
        lookback_hours: float = 6.0,
        limit: int = 20,
    ) -> list[NewsItem]:
        ib = self._require()
        codes = await self._news_provider_codes()
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=lookback_hours)
        items: dict[str, NewsItem] = {}
        for sym in (symbols or ["SPY"])[:10]:
            try:
                stock = await self._stock(sym)
                news = await _timed(
                    ib.reqHistoricalNewsAsync(
                        stock.conId, codes,
                        start.strftime("%Y-%m-%d %H:%M:%S.0"),
                        end.strftime("%Y-%m-%d %H:%M:%S.0"),
                        limit,
                    ),
                    f"{sym} news",
                )
            except Exception as exc:  # noqa: BLE001 - news is optional signal
                log.warning("ibkr_data.news_failed", symbol=sym, error=str(exc))
                continue
            for n in news or []:
                created = n.time if isinstance(n.time, datetime) else end
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                prev = items.get(n.articleId)
                items[n.articleId] = NewsItem(
                    id=n.articleId,
                    headline=_NEWS_META.sub("", n.headline or "").strip(),
                    source=n.providerCode,
                    symbols=sorted({sym, *(prev.symbols if prev else [])}),
                    created_at=created,
                )
        return sorted(items.values(), key=lambda i: i.created_at, reverse=True)[:limit]

    async def _news_provider_codes(self) -> str:
        if self._news_codes is None:
            try:
                providers = await _timed(self._require().reqNewsProvidersAsync(), "news providers")
                self._news_codes = "+".join(p.code for p in providers or []) or _NEWS_PROVIDERS_FALLBACK
            except Exception:  # noqa: BLE001
                return _NEWS_PROVIDERS_FALLBACK
        return self._news_codes

    # ── market clock ──────────────────────────────────────────────────────

    async def is_market_open(self) -> bool:
        return (await self.get_market_clock())["is_open"]

    async def get_market_clock(self) -> dict:
        """From SPY's liquid (regular) trading hours, so exchange holidays and
        half days come from IBKR."""
        sessions = await self._sessions()
        now = datetime.now(timezone.utc)
        current = next((s for s in sessions if s[0] <= now < s[1]), None)
        upcoming = next((s for s in sessions if s[0] > now), None)
        nxt = current or upcoming
        return {
            "is_open": current is not None,
            "timestamp": now.isoformat(),
            "next_open": (upcoming or nxt)[0].isoformat() if (upcoming or nxt) else None,
            "next_close": nxt[1].isoformat() if nxt else None,
        }

    async def _sessions(self) -> list[tuple[datetime, datetime]]:
        if self._hours and time.monotonic() - self._hours[0] < _HOURS_TTL_SECONDS:
            return self._hours[1]
        ib = self._require()
        details = await _timed(ib.reqContractDetailsAsync(await self._stock("SPY")), "SPY trading hours")
        if not details:
            raise LookupError("IBKR: no trading hours for SPY")
        sessions = parse_trading_hours(details[0].liquidHours, details[0].timeZoneId or "US/Eastern")
        self._hours = (time.monotonic(), sessions)
        return sessions

    # ── contracts ─────────────────────────────────────────────────────────

    async def _stock(self, symbol: str) -> Any:
        contract = self._stocks.get(symbol)
        if contract is None:
            from ib_async import Stock

            ib = self._require()
            contract = Stock(symbol, "SMART", "USD")
            qualified = await _timed(ib.qualifyContractsAsync(contract), f"{symbol} contract lookup")
            if not qualified or not getattr(qualified[0], "conId", 0):
                raise LookupError(f"IBKR: unknown stock {symbol}")
            contract = qualified[0]
            self._stocks[symbol] = contract
        return contract

    async def _direct_stock(self, symbol: str) -> Any:
        contract = self._direct.get(symbol)
        if contract is None:
            from ib_async import Stock

            smart = await self._stock(symbol)
            contract = Stock(symbol, smart.primaryExchange or "SMART", "USD")
            contract.conId = smart.conId
            self._direct[symbol] = contract
        return contract

    async def _expiration_dates(self, symbol: str) -> list[date]:
        hit = self._expirations.get(symbol)
        if hit and time.monotonic() - hit[0] < _EXPIRATIONS_TTL_SECONDS:
            return hit[1]
        ib = self._require()
        stock = await self._stock(symbol)
        params = await _timed(
            ib.reqSecDefOptParamsAsync(symbol, "", "STK", stock.conId), f"{symbol} option expirations"
        )
        own = [p for p in params or [] if p.tradingClass == symbol] or list(params or [])
        dates = sorted({datetime.strptime(e, "%Y%m%d").date() for p in own for e in p.expirations})
        self._expirations[symbol] = (time.monotonic(), dates)
        return dates

    async def _contracts_for_expiry(self, symbol: str, exp: date) -> list[Any]:
        key = (symbol, exp)
        hit = self._expiry_contracts.get(key)
        if hit and time.monotonic() - hit[0] < _CONTRACTS_TTL_SECONDS:
            return hit[1]
        from ib_async import Option

        ib = self._require()
        details = await _timed(
            ib.reqContractDetailsAsync(
                Option(symbol, exp.strftime("%Y%m%d"), exchange="SMART", currency="USD")
            ),
            f"{symbol} {exp} option contracts",
            45.0,
        )
        contracts = [d.contract for d in details or []]
        # Adjusted (post-split/merger) series have their own trading class.
        own = [c for c in contracts if c.tradingClass == symbol] or contracts
        self._expiry_contracts[key] = (time.monotonic(), own)
        from app.brokers.ibkr_broker import to_occ

        for c in own:
            self._options.setdefault(to_occ(c), c)
        return own

    # ── streaming ─────────────────────────────────────────────────────────

    async def _stream(
        self,
        contracts: list[Any],
        ready: Callable[[Any], bool],
        deadline: float,
        generic_ticks: str = "",
    ) -> list[Any]:
        """Subscribe in batches, wait until each batch is complete (or stops
        improving, or hits the deadline), cancel, and return the tickers."""
        ib = self._require()
        out: list[Any] = []
        async with self._lines:
            for i in range(0, len(contracts), _STREAM_BATCH):
                batch = contracts[i: i + _STREAM_BATCH]
                tickers = [ib.reqMktData(c, generic_ticks, False, False) for c in batch]
                try:
                    started = last_change = time.monotonic()
                    done = 0
                    while True:
                        await asyncio.sleep(0.05)
                        n = sum(1 for t in tickers if ready(t))
                        now = time.monotonic()
                        if n != done:
                            done, last_change = n, now
                        if n == len(tickers) or now - started >= deadline:
                            break
                        if n and now - last_change >= _STREAM_SETTLE_SECONDS and n >= 0.9 * len(tickers):
                            break
                finally:
                    for c in batch:
                        try:
                            ib.cancelMktData(c)
                        except Exception:  # noqa: BLE001 - already gone
                            pass
                out.extend(tickers)
        return out


# ── helpers ───────────────────────────────────────────────────────────────

def _mid(t: Any) -> float:
    return (_px(t.bid) + _px(t.ask)) / 2 if _has_two_sided(t) else 0.0


def _realtime_of(t: Any, ready: Callable[[Any], bool]) -> bool | None:
    """Delayed if IBKR said so; real-time if data arrived without that;
    unknown if nothing arrived."""
    if getattr(t, "marketDataType", 1) in _DELAYED_TYPES:
        return False
    return True if ready(t) else None


def _bar(symbol: str, b: Any) -> Bar:
    ts = b.date
    if not isinstance(ts, datetime):          # daily bars come as dates
        ts = datetime.combine(ts, dtime(), tzinfo=timezone.utc)
    elif ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    vwap = _px(getattr(b, "average", None))
    return Bar(
        symbol=symbol, timestamp=ts,
        open=float(b.open), high=float(b.high), low=float(b.low), close=float(b.close),
        volume=int(_px(b.volume)), vwap=vwap or None,
    )


def _option_from(contract: Any, t: Any, spot: float, now: datetime, symbol: str | None = None) -> OptionContract:
    from app.brokers.ibkr_broker import to_occ

    right = OptionRight.CALL if contract.right.startswith("C") else OptionRight.PUT
    expiry = datetime.combine(
        datetime.strptime(contract.lastTradeDateOrContractMonth[:8], "%Y%m%d").date(),
        dtime(), tzinfo=timezone.utc,
    )
    bid, ask = _px(t.bid), _px(t.ask)
    mid = (bid + ask) / 2 if bid and ask else 0.0
    greeks = getattr(t, "modelGreeks", None)
    delta = getattr(greeks, "delta", None)
    if delta is None or not math.isfinite(delta):
        delta = _estimate_delta(spot, float(contract.strike), _years_to_expiry(expiry, now), right, mid) if spot else None
    oi = getattr(t, "callOpenInterest" if right == OptionRight.CALL else "putOpenInterest", 0)
    return OptionContract(
        symbol=symbol or to_occ(contract),
        underlying=contract.symbol,
        expiration=expiry,
        strike=float(contract.strike),
        right=right,
        bid=bid,
        ask=ask,
        last=mid,
        volume=int(_px(t.volume)),
        open_interest=int(_px(oi)),
        delta=round(float(delta), 4) if delta is not None else None,
    )


def parse_trading_hours(spec: str, tz_name: str) -> list[tuple[datetime, datetime]]:
    """IBKR hours ("20261222:0930-20261222:1600;20261225:CLOSED;...") →
    sorted UTC (open, close) sessions."""
    tz = ZoneInfo({"US/Eastern": "America/New_York", "EST5EDT": "America/New_York"}.get(tz_name, tz_name))
    sessions = []
    for part in (spec or "").split(";"):
        if not part or "CLOSED" in part or "-" not in part:
            continue
        a, b = part.split("-", 1)
        try:
            start = datetime.strptime(a, "%Y%m%d:%H%M").replace(tzinfo=tz)
            end = datetime.strptime(b, "%Y%m%d:%H%M").replace(tzinfo=tz)
        except ValueError:
            continue
        sessions.append((start.astimezone(timezone.utc), end.astimezone(timezone.utc)))
    return sorted(sessions)
