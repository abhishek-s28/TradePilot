"""Interactive Brokers adapter (ib_async → IB Gateway / TWS on this machine).

Paper vs live is decided twice:
  1. Settings: IBKR_TRADING_PAPER (default true). Live also needs every gate
     in Settings.can_trade_live; the factory enforces that.
  2. The connected account itself. IBKR paper account ids start with "D"
     (e.g. DU1234567). In paper mode we refuse to run against anything else,
     so a Gateway logged in to a real account can never be traded by accident.

Option symbols cross this boundary in OCC format (TLT270108C00081000), the
same as the Alpaca adapter; conversion to IB contracts happens here.

Only async ib_async calls and its cached state are used: the sync helpers
(ib.sleep / ib.run) need nest_asyncio, which does not work under uvloop.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.brokers.base import BrokerAdapter, BrokerOrder
from app.core.logging import get_logger
from app.core.settings import get_settings
from app.market.session import MarketSession, classify_us_equity_session
from app.models.domain import (
    AccountSnapshot,
    AssetClass,
    OrderProposal,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TimeInForce,
)

log = get_logger(__name__)

_OCC = re.compile(r"^(?P<root>[A-Z.]{1,6})(?P<date>\d{6})(?P<right>[CP])(?P<strike>\d{8})$")
# permId is assigned by IBKR shortly after submit; wait this long for it.
_PERM_ID_WAIT_SECONDS = 3.0
_FX_TTL_SECONDS = 3600.0
# IB Gateway sometimes never answers a request (seen with completed orders).
# Every awaited request gets a deadline so one silent reply cannot freeze the
# scan or exit loops.
_REQUEST_TIMEOUT_SECONDS = 15.0
_COMPLETED_RETRY_SECONDS = 600.0


async def _timed(awaitable, what: str):
    try:
        return await asyncio.wait_for(awaitable, _REQUEST_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise TimeoutError(f"IBKR {what} timed out after {_REQUEST_TIMEOUT_SECONDS:.0f}s") from exc


class NotYetEnabledError(RuntimeError):
    """Kept for backwards compatibility with callers that caught the stub's error."""


class IBKRAccountMismatchError(RuntimeError):
    pass


@dataclass(frozen=True)
class OccParts:
    root: str
    expiry: str  # YYYYMMDD
    right: str  # C | P
    strike: float


def parse_occ(symbol: str) -> OccParts | None:
    m = _OCC.match(symbol.replace(" ", "").upper())
    if not m:
        return None
    d = m.group("date")
    return OccParts(
        root=m.group("root"),
        expiry=f"20{d}",
        right=m.group("right"),
        strike=int(m.group("strike")) / 1000,
    )


def to_occ(contract: Any) -> str:
    """IB option contract → OCC symbol. Falls back to the stock symbol."""
    if getattr(contract, "secType", "") != "OPT":
        return str(getattr(contract, "symbol", ""))
    local = str(getattr(contract, "localSymbol", "") or "").replace(" ", "")
    if parse_occ(local):
        return local
    expiry = str(contract.lastTradeDateOrContractMonth)[2:8]
    strike = int(round(float(contract.strike) * 1000))
    return f"{contract.symbol}{expiry}{contract.right[:1]}{strike:08d}"


def is_paper_account(account_id: str) -> bool:
    return account_id.upper().startswith("D")


def map_status(status: str, filled: float) -> OrderStatus:
    if status == "Filled":
        return OrderStatus.FILLED
    if status in {"Cancelled", "ApiCancelled"}:
        return OrderStatus.CANCELED
    if status == "Inactive":
        return OrderStatus.REJECTED
    if filled and filled > 0:
        return OrderStatus.PARTIALLY_FILLED
    if status in {"Submitted", "PreSubmitted"}:
        return OrderStatus.SUBMITTED
    return OrderStatus.PENDING


class IBKRBroker(BrokerAdapter):
    supports_live = True
    supports_auctions = True

    def __init__(self, *, paper: bool = True, ib: Any | None = None) -> None:
        self._settings = get_settings()
        self._paper = paper
        self._ib = ib  # injectable for tests
        self._account = ""
        self._pnl = None
        self._fx: tuple[str, float, float] | None = None  # (base, fetched_at, rate)
        self._completed_retry_at = 0.0
        self.name = "ibkr_paper" if paper else "ibkr_live"
        self.supports_live = not paper

    # ── lifecycle ─────────────────────────────────────────────────────────

    async def connect(self) -> None:
        s = self._settings
        if self._ib is None:
            from ib_async import IB

            self._ib = IB()
        if not self._ib.isConnected():
            try:
                await self._ib.connectAsync(
                    s.ibkr_host, s.ibkr_port, clientId=s.ibkr_client_id, timeout=10
                )
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(
                    f"Could not reach IB Gateway/TWS at {s.ibkr_host}:{s.ibkr_port}. "
                    "Start it, log in, and enable API connections "
                    "(Configure → API → Settings → 'Enable ActiveX and Socket Clients'). "
                    f"Cause: {exc}"
                ) from exc
        self._account = self._select_account()
        if self._paper and not is_paper_account(self._account):
            self._ib.disconnect()
            raise IBKRAccountMismatchError(
                f"IBKR_TRADING_PAPER=true but the Gateway is logged in to account "
                f"{self._account}, which is not a paper account (paper ids start with 'D'). "
                "Refusing to trade. Log in to the paper account instead."
            )
        if not self._paper and is_paper_account(self._account):
            log.warning("ibkr.live_mode_on_paper_account", account=self._account)
        try:
            self._pnl = self._ib.reqPnL(self._account)
        except Exception as exc:  # noqa: BLE001 - daily P&L is optional
            log.warning("ibkr.pnl_subscribe_failed", error=str(exc))
        log.info("ibkr_broker.connected", paper=self._paper, account=self._account)

    def _select_account(self) -> str:
        accounts = list(self._ib.managedAccounts() or [])
        wanted = self._settings.ibkr_account.strip()
        if wanted:
            if wanted not in accounts:
                raise IBKRAccountMismatchError(
                    f"IBKR_ACCOUNT={wanted} is not among the logged-in accounts {accounts}."
                )
            return wanted
        if not accounts:
            raise IBKRAccountMismatchError("IB Gateway reports no managed accounts.")
        return accounts[0]

    async def disconnect(self) -> None:
        if self._ib is not None and self._ib.isConnected():
            self._ib.disconnect()

    async def is_connected(self) -> bool:
        return bool(self._ib is not None and self._ib.isConnected())

    async def is_market_open(self) -> bool:
        return classify_us_equity_session().session == MarketSession.REGULAR

    # ── account / positions / orders ──────────────────────────────────────

    async def get_account(self) -> AccountSnapshot:
        ib = self._require()
        values = await _timed(ib.accountSummaryAsync(self._account), "account summary")
        tags = {v.tag: v for v in values if v.account in ("", self._account)}
        base = tags["NetLiquidation"].currency if "NetLiquidation" in tags else "USD"
        usd = await self._usd_rate(base)

        def amount(tag: str) -> float:
            v = tags.get(tag)
            return float(v.value) / usd if v is not None and v.value not in ("", None) else 0.0

        positions = await self.get_positions()
        daily = 0.0
        if self._pnl is not None and _finite(getattr(self._pnl, "dailyPnL", None)):
            daily = float(self._pnl.dailyPnL) / usd
        return AccountSnapshot(
            cash=amount("TotalCashValue"),
            equity=amount("NetLiquidation"),
            # Long options are paid in full, so spendable funds — not the
            # margin-multiplied BuyingPower — is what limits new entries.
            buying_power=amount("AvailableFunds"),
            positions_value=sum(p.market_value for p in positions),
            daily_pnl=round(daily, 2),
            open_positions=len(positions),
        )

    async def _usd_rate(self, base: str) -> float:
        """Base-currency units per USD (1.0 for a USD-based account).

        IBKR Canada accounts usually report in CAD while the bot trades USD
        contracts, so account values are converted to USD for sizing. IBKR
        only reports a USD ExchangeRate once the account holds USD, so fall
        back to IBKR's own USD.<base> midpoint (cached for an hour). If no
        rate can be found we refuse to size trades rather than guess.
        """
        if not base or base.upper() in ("USD", "BASE"):
            return 1.0
        for v in self._ib.accountValues(self._account):
            if v.tag in ("ExchangeRate", "$LEDGER-ExchangeRate") and v.currency == "USD":
                rate = _positive(v.value)
                if rate:
                    return rate
        now = asyncio.get_running_loop().time()
        if self._fx and self._fx[0] == base and now - self._fx[1] < _FX_TTL_SECONDS:
            return self._fx[2]
        rate = await self._fetch_fx(base)
        if not rate:
            raise RuntimeError(
                f"Cannot convert {base} account values to USD (no IBKR FX rate); "
                "refusing to size trades."
            )
        self._fx = (base, now, rate)
        return rate

    async def _fetch_fx(self, base: str) -> float | None:
        from ib_async import Forex

        try:
            bars = await _timed(
                self._ib.reqHistoricalDataAsync(
                    Forex(f"USD{base.upper()}"),
                    endDateTime="",
                    durationStr="2 D",
                    barSizeSetting="1 hour",
                    whatToShow="MIDPOINT",
                    useRTH=False,
                ),
                "USD FX rate",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("ibkr.fx_fetch_failed", base=base, error=str(exc))
            return None
        return _positive(bars[-1].close) if bars else None

    async def get_positions(self) -> list[Position]:
        ib = self._require()
        now = datetime.now(timezone.utc)
        out: list[Position] = []
        for item in ib.portfolio(self._account):
            if not item.position:
                continue
            c = item.contract
            is_opt = c.secType == "OPT"
            mult = float(c.multiplier or 100) if is_opt else 1.0
            out.append(
                Position(
                    symbol=to_occ(c),
                    asset_class=AssetClass.OPTION if is_opt else AssetClass.STOCK,
                    qty=int(item.position),
                    avg_price=float(item.averageCost) / mult,
                    current_price=float(item.marketPrice),
                    unrealized_pnl=float(item.unrealizedPNL or 0.0),
                    realized_pnl=float(item.realizedPNL or 0.0),
                    opened_at=now,
                )
            )
        return out

    async def get_orders(self) -> list[BrokerOrder]:
        ib = self._require()
        trades = {}
        # ib.trades() is kept live by the connection (startup download plus
        # status events); completed orders from earlier sessions are extra.
        completed: list = []
        now = asyncio.get_running_loop().time()
        if now >= self._completed_retry_at:
            try:
                completed = list(
                    await _timed(ib.reqCompletedOrdersAsync(apiOnly=True), "completed orders")
                )
            except TimeoutError as exc:
                # Don't pay the timeout on every cycle; live trades still update.
                self._completed_retry_at = now + _COMPLETED_RETRY_SECONDS
                log.warning("ibkr.completed_orders_unavailable", error=str(exc))
        for t in list(ib.trades()) + completed:
            order = _order_from_trade(t)
            trades[order.id] = order
        # Some Gateway sessions never answer open/completed-order requests,
        # but executions still come back: use fills to learn about orders
        # this connection didn't see (e.g. placed before a restart).
        by_perm = {o.raw["perm_id"]: o for o in trades.values() if o.raw["perm_id"]}
        for order in await self._orders_from_executions():
            known = trades.get(order.id)
            if known is None:
                # A completed order from before a restart has lost its API id
                # and is listed under permId: the same order, not a second one.
                twin = by_perm.get(order.raw["perm_id"])
                if twin is not None:
                    trades.pop(twin.id, None)
                    order.raw = _merged(twin.raw, order.raw)
                trades[order.id] = order
            elif (
                known.status not in (OrderStatus.FILLED, OrderStatus.CANCELED)
                and order.filled_qty > known.filled_qty
            ):
                order.raw = _merged(known.raw, order.raw)
                trades[order.id] = order
            elif (
                known.status == OrderStatus.FILLED
                and not known.filled_qty
                and known.raw["symbol"] == order.raw["symbol"]
            ):
                # Completed orders come back without what they filled at.
                known.filled_qty = order.filled_qty
                known.avg_fill_price = order.avg_fill_price
        return list(trades.values())

    async def _orders_from_executions(self) -> list[BrokerOrder]:
        try:
            fills = list(await _timed(self._ib.reqExecutionsAsync(), "executions"))
        except TimeoutError as exc:
            log.warning("ibkr.executions_unavailable", error=str(exc))
            return []
        latest: dict[str, Any] = {}
        for f in fills:
            ex = f.execution
            if not ex.orderId:
                continue
            key = f"oid-{ex.clientId}-{ex.orderId}"
            prev = latest.get(key)
            if prev is None or float(ex.cumQty) >= float(prev.execution.cumQty):
                latest[key] = f
        out = []
        for key, f in latest.items():
            ex = f.execution
            out.append(
                BrokerOrder(
                    id=key,
                    # Total order size isn't in an execution; the ledger sync
                    # downgrades to partially_filled when qty is larger.
                    status=OrderStatus.FILLED,
                    filled_qty=int(float(ex.cumQty)),
                    avg_fill_price=float(ex.avgPrice) or None,
                    raw={
                        "symbol": to_occ(f.contract),
                        "side": {"BOT": "buy", "SLD": "sell"}.get(getattr(ex, "side", ""), ""),
                        "ib_status": "Execution",
                        "order_id": ex.orderId,
                        "perm_id": ex.permId,
                        "filled_at": ex.time.isoformat() if ex.time else None,
                    },
                )
            )
        return out

    # ── trading ───────────────────────────────────────────────────────────

    async def place_order(self, proposal: OrderProposal) -> BrokerOrder:
        ib = self._require()
        contract = await self._contract_for(proposal)
        order = _build_order(proposal, self._account)
        trade = ib.placeOrder(contract, order)
        deadline = asyncio.get_running_loop().time() + _PERM_ID_WAIT_SECONDS
        while not trade.order.permId and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        result = _order_from_trade(trade)
        log.info(
            "ibkr_order.submitted",
            paper=self._paper,
            symbol=proposal.symbol,
            qty=proposal.qty,
            order_type=proposal.order_type.value,
            limit_price=proposal.limit_price,
            strategy=proposal.strategy_name,
            order_id=result.id,
            status=result.status.value,
        )
        if result.status == OrderStatus.REJECTED:
            raise RuntimeError(f"IBKR rejected order: {_last_error(trade)}")
        return result

    async def cancel_order(self, order_id: str) -> bool:
        ib = self._require()
        for t in ib.openTrades():
            if _order_key(t) == order_id:
                ib.cancelOrder(t.order)
                return True
        log.warning("ibkr_order.cancel_not_found", order_id=order_id)
        return False

    async def close_position(self, symbol: str, *, at_open: bool = False) -> BrokerOrder | None:
        """Sell at the market now, or with `at_open` in the next opening auction."""
        ib = self._require()
        for item in ib.portfolio(self._account):
            if item.position and to_occ(item.contract) == symbol:
                from ib_async import MarketOrder

                qty = abs(float(item.position))
                action = "SELL" if item.position > 0 else "BUY"
                # The exit loop asks again every few seconds until the position
                # is gone. A second order while the first is still working
                # could fill too and flip the account short.
                working = next(
                    (t for t in ib.openTrades()
                     if t.order.action == action and to_occ(t.contract) == symbol),
                    None,
                )
                if working is not None:
                    log.info("ibkr_position.close_already_working", symbol=symbol, order_id=_order_key(working))
                    return None
                contract = item.contract
                if not contract.exchange:
                    contract.exchange = "SMART"
                order = MarketOrder(action, qty, account=self._account, tif="OPG" if at_open else "DAY")
                return _order_from_trade(ib.placeOrder(contract, order))
        log.warning("ibkr_position.close_not_found", symbol=symbol)
        return None

    async def _contract_for(self, proposal: OrderProposal):
        from ib_async import Bag, ComboLeg, Option, Stock

        ib = self._require()
        if proposal.asset_class != AssetClass.OPTION:
            [stock] = await _timed(
                ib.qualifyContractsAsync(Stock(proposal.symbol, "SMART", "USD")), "contract lookup"
            )
            return _must(stock, proposal.symbol)

        legs = list(proposal.legs or [proposal.symbol])
        options = []
        for leg in legs:
            parts = parse_occ(leg)
            if parts is None:
                raise ValueError(f"Not an OCC option symbol: {leg}")
            options.append(
                Option(parts.root, parts.expiry, parts.strike, parts.right, "SMART", "100", "USD")
            )
        qualified = await _timed(ib.qualifyContractsAsync(*options), "option contract lookup")
        for leg, c in zip(legs, qualified):
            _must(c, leg)
        if len(qualified) == 1:
            return qualified[0]

        leg_sides = (proposal.signal_values or {}).get("leg_sides", {})
        combo = [
            ComboLeg(
                conId=c.conId,
                ratio=1,
                action="SELL" if str(leg_sides.get(leg, "buy")).lower() == "sell" else "BUY",
                exchange="SMART",
            )
            for leg, c in zip(legs, qualified)
        ]
        return Bag(symbol=qualified[0].symbol, exchange="SMART", currency="USD", comboLegs=combo)

    def _require(self):
        if self._ib is None or not self._ib.isConnected():
            raise RuntimeError("IBKR broker is not connected.")
        return self._ib


# ── helpers ───────────────────────────────────────────────────────────────


def _build_order(proposal: OrderProposal, account: str):
    from ib_async import LimitOrder, MarketOrder, Order, StopLimitOrder, StopOrder

    action = "BUY" if proposal.side == Side.BUY else "SELL"
    qty = proposal.qty
    common = {
        "account": account,
        "tif": _tif(proposal.time_in_force),
        "outsideRth": bool(
            proposal.extended_hours and proposal.asset_class == AssetClass.STOCK
        ),
    }
    if proposal.asset_class == AssetClass.OPTION and len(proposal.legs) > 1:
        if proposal.limit_price is None:
            raise ValueError("Multi-leg option orders require a net limit_price.")
        # IB combo convention: BUY the bag; positive = net debit, negative = credit.
        net = abs(proposal.limit_price)
        if (proposal.est_cost_usd or proposal.estimated_cost) < 0:
            net = -net
        return LimitOrder("BUY", qty, net, **common)
    if proposal.order_type == OrderType.MARKET:
        return MarketOrder(action, qty, **common)
    if proposal.order_type == OrderType.MARKET_ON_CLOSE:
        return Order(orderType="MOC", action=action, totalQuantity=qty, **common)
    if proposal.order_type == OrderType.LIMIT:
        if proposal.limit_price is None:
            raise ValueError("Limit orders require limit_price.")
        return LimitOrder(action, qty, proposal.limit_price, **common)
    if proposal.order_type == OrderType.STOP:
        if proposal.stop_price is None:
            raise ValueError("Stop orders require stop_price.")
        return StopOrder(action, qty, proposal.stop_price, **common)
    if proposal.order_type == OrderType.STOP_LIMIT:
        if proposal.stop_price is None or proposal.limit_price is None:
            raise ValueError("Stop-limit orders require stop_price and limit_price.")
        return StopLimitOrder(action, qty, proposal.limit_price, proposal.stop_price, **common)
    raise ValueError(f"Unsupported order type: {proposal.order_type}")


def _tif(tif: TimeInForce) -> str:
    return {TimeInForce.GTC: "GTC", TimeInForce.IOC: "IOC"}.get(tif, "DAY")


def _order_key(trade: Any) -> str:
    """Stable id for an order across its whole life.

    API orders get (clientId, orderId) the moment they're placed, while
    IBKR's permId can arrive seconds later; keying on permId made the same
    order show up under two ids. permId is only used for orders without an
    API orderId (placed outside this bot).
    """
    oid = getattr(trade.order, "orderId", 0)
    if oid:
        return f"oid-{trade.order.clientId}-{oid}"
    perm = getattr(trade.order, "permId", 0) or getattr(trade.orderStatus, "permId", 0)
    return str(perm)


def _order_from_trade(trade: Any) -> BrokerOrder:
    st = trade.orderStatus
    filled = float(getattr(st, "filled", 0) or 0)
    avg = float(getattr(st, "avgFillPrice", 0) or 0)
    fill_times = [f.time for f in getattr(trade, "fills", []) or [] if getattr(f, "time", None)]
    return BrokerOrder(
        id=_order_key(trade),
        status=map_status(str(st.status), filled),
        filled_qty=int(filled),
        avg_fill_price=avg if avg > 0 else None,
        raw={
            "symbol": to_occ(trade.contract),
            **_order_details(trade.order),
            "ib_status": str(st.status),
            "order_id": trade.order.orderId,
            "perm_id": trade.order.permId,
            "filled_at": max(fill_times).isoformat() if fill_times else None,
            "rejection_reason": _last_error(trade) if st.status == "Inactive" else None,
        },
    )


def _merged(old: dict, new: dict) -> dict:
    return {**old, **{k: v for k, v in new.items() if v}}


_ORDER_TYPES = {"MKT": "market", "LMT": "limit", "STP": "stop", "STP LMT": "stop_limit", "MOC": "market_on_close"}


def _order_details(order: Any) -> dict[str, Any]:
    """What was ordered, for display."""
    def number(name: str) -> float | None:
        value = _positive(getattr(order, name, None))
        return value if value is not None and value < 1e9 else None  # IBKR sends 1.8e308 for "not set"

    kind = str(getattr(order, "orderType", "") or "")
    return {
        "side": str(getattr(order, "action", "") or "").lower(),
        # Completed orders have totalQuantity 0 and the size in filledQuantity.
        "qty": int(number("totalQuantity") or number("filledQuantity") or 0) or "",
        "order_type": _ORDER_TYPES.get(kind, kind.lower()),
        "limit_price": number("lmtPrice") if "LMT" in kind else None,
        "stop_price": number("auxPrice") if kind.startswith("STP") else None,
        "time_in_force": str(getattr(order, "tif", "") or "").lower(),
    }


def _last_error(trade: Any) -> str:
    for entry in reversed(getattr(trade, "log", []) or []):
        if getattr(entry, "errorCode", 0):
            return f"{entry.errorCode}: {entry.message}"
    return str(getattr(trade.orderStatus, "status", "unknown"))


def _must(contract: Any, label: str):
    if contract is None or not getattr(contract, "conId", 0):
        raise ValueError(f"IBKR could not resolve contract for {label}")
    return contract


def _positive(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 and _finite(f) else None


def _finite(value: Any) -> bool:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return f == f and f not in (float("inf"), float("-inf"))
