"""IBKR adapter tests against a fake ib_async connection (no Gateway needed)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from ib_async import Option, Order, OrderStatus as IBOrderStatus, Stock, Trade

from app.brokers.ibkr_broker import (
    IBKRAccountMismatchError,
    IBKRBroker,
    is_paper_account,
    map_status,
    parse_occ,
    to_occ,
)
from app.core.settings import TradingMode
from app.models.domain import AssetClass, OrderProposal, OrderStatus, OrderType, Side


class FakeIB:
    def __init__(self, account="DU1234567", rate="1.37", fx_close=True):
        self.fx_close = fx_close
        self.connected = False
        self.account = account
        self.rate = rate
        self.placed: list[Trade] = []
        self.completed: list[Trade] = []
        self.items = []
        self.canceled = []

    def isConnected(self):
        return self.connected

    async def connectAsync(self, host, port, clientId, timeout):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def managedAccounts(self):
        return [self.account]

    def reqPnL(self, account):
        return SimpleNamespace(dailyPnL=-13.7)

    async def accountSummaryAsync(self, account):
        def v(tag, value):
            return SimpleNamespace(account=account, tag=tag, value=value, currency="CAD")

        return [v("NetLiquidation", "1370"), v("TotalCashValue", "685"), v("AvailableFunds", "548")]

    def accountValues(self, account):
        if self.rate is None:
            return []
        return [SimpleNamespace(tag="ExchangeRate", currency="USD", value=self.rate)]

    async def reqHistoricalDataAsync(self, contract, **kw):
        self.fx_requests = getattr(self, "fx_requests", 0) + 1
        assert contract.symbol == "USD" and contract.currency == "CAD"
        return [SimpleNamespace(close=1.25)] if self.fx_close else []

    def portfolio(self, account):
        return self.items

    def trades(self):
        return list(self.placed)

    def openTrades(self):
        return [t for t in self.placed if t.orderStatus.status in IBOrderStatus.ActiveStates]

    async def reqCompletedOrdersAsync(self, apiOnly):
        return list(self.completed)

    async def qualifyContractsAsync(self, *contracts):
        for i, c in enumerate(contracts):
            c.conId = 1000 + i
        return list(contracts)

    executions: list = []

    async def reqExecutionsAsync(self):
        return list(self.executions)

    def placeOrder(self, contract, order):
        order.clientId = 1
        order.orderId = 10 + len(self.placed)
        order.permId = 555000 + len(self.placed)
        trade = Trade(contract=contract, order=order, orderStatus=IBOrderStatus(status="Submitted"))
        self.placed.append(trade)
        return trade

    def cancelOrder(self, order):
        self.canceled.append(order.permId)


def _proposal(**kw) -> OrderProposal:
    data = dict(
        strategy_name="weekly_momentum",
        symbol="TLT270108C00081000",
        asset_class=AssetClass.OPTION,
        side=Side.BUY,
        qty=1,
        legs=["TLT270108C00081000"],
        order_type=OrderType.LIMIT,
        limit_price=0.42,
        estimated_cost=42.0,
        estimated_max_loss=42.0,
        reason="test",
        risk_score=0.2,
    )
    data.update(kw)
    return OrderProposal(**data)


async def _connected(fake: FakeIB | None = None, paper=True) -> tuple[IBKRBroker, FakeIB]:
    fake = fake or FakeIB()
    broker = IBKRBroker(paper=paper, ib=fake)
    await broker.connect()
    return broker, fake


# ── pure helpers ──────────────────────────────────────────────────────────


def test_parse_occ_and_back():
    p = parse_occ("TLT270108C00081000")
    assert p.root == "TLT" and p.expiry == "20270108" and p.right == "C" and p.strike == 81.0
    c = Option("TLT", "20270108", 81.0, "C", "SMART")
    assert to_occ(c) == "TLT270108C00081000"
    c.localSymbol = "TLT   270108C00081000"
    assert to_occ(c) == "TLT270108C00081000"
    assert parse_occ("AAPL") is None


def test_fractional_strike_round_trip():
    p = parse_occ("XLE270122P00060500")
    assert p.strike == 60.5
    assert to_occ(Option("XLE", "20270122", 60.5, "P")) == "XLE270122P00060500"


def test_paper_account_detection():
    assert is_paper_account("DU1234567")
    assert not is_paper_account("U7654321")


def test_status_mapping():
    assert map_status("Filled", 1) == OrderStatus.FILLED
    assert map_status("Cancelled", 0) == OrderStatus.CANCELED
    assert map_status("Inactive", 0) == OrderStatus.REJECTED
    assert map_status("Submitted", 0) == OrderStatus.SUBMITTED
    assert map_status("Submitted", 1) == OrderStatus.PARTIALLY_FILLED
    assert map_status("PendingSubmit", 0) == OrderStatus.PENDING


# ── safety ────────────────────────────────────────────────────────────────


async def test_paper_mode_refuses_live_account():
    fake = FakeIB(account="U7654321")
    with pytest.raises(IBKRAccountMismatchError):
        await IBKRBroker(paper=True, ib=fake).connect()
    assert not fake.connected


async def test_configured_account_must_be_logged_in(monkeypatch):
    from app.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "ibkr_account", "DU9999999")
    with pytest.raises(IBKRAccountMismatchError):
        await IBKRBroker(paper=True, ib=FakeIB()).connect()


async def test_factory_routes_ibkr_paper_without_live_gates(db, monkeypatch):
    from app.brokers import factory
    from app.core.settings import get_settings

    s = get_settings()
    for k, v in dict(
        broker="ibkr", ibkr_trading_paper=True, live_trading_enabled=False,
        live_trading_unlocked=False, trading_mode=TradingMode.AUTO,
    ).items():
        monkeypatch.setattr(s, k, v)

    async def fake_connect(self):
        self._ib = FakeIB()
        self._ib.connected = True
        self._account = "DU1234567"

    monkeypatch.setattr(IBKRBroker, "connect", fake_connect)
    broker = await factory.get_broker()
    assert broker.name == "ibkr_paper"
    assert broker.supports_live is False
    assert s.can_trade_live is False


# ── account / positions ───────────────────────────────────────────────────


async def test_account_values_converted_from_cad_to_usd():
    broker, _ = await _connected()
    acct = await broker.get_account()
    assert acct.equity == pytest.approx(1000.0)
    assert acct.cash == pytest.approx(500.0)
    assert acct.buying_power == pytest.approx(400.0)
    assert acct.daily_pnl == pytest.approx(-10.0)


async def test_cad_only_account_fetches_usdcad_and_caches_it():
    # A fresh CAD account holds no USD, so IBKR reports no USD exchange rate.
    broker, fake = await _connected(FakeIB(rate=None))
    acct = await broker.get_account()
    assert acct.equity == pytest.approx(1370 / 1.25)
    await broker.get_account()
    assert fake.fx_requests == 1


async def test_refuses_to_size_without_any_fx_rate():
    broker, _ = await _connected(FakeIB(rate=None, fx_close=False))
    with pytest.raises(RuntimeError, match="refusing to size"):
        await broker.get_account()


async def test_option_position_uses_per_share_average_cost():
    broker, fake = await _connected()
    fake.items = [
        SimpleNamespace(
            contract=Option("TLT", "20270108", 81.0, "C", "SMART", "100", "USD"),
            position=1.0, marketPrice=0.45, averageCost=41.0,
            unrealizedPNL=4.0, realizedPNL=0.0,
        ),
        SimpleNamespace(
            contract=Stock("AAPL", "SMART", "USD"), position=0.0, marketPrice=1,
            averageCost=1, unrealizedPNL=0, realizedPNL=0,
        ),
    ]
    [pos] = await broker.get_positions()
    assert pos.symbol == "TLT270108C00081000"
    assert pos.asset_class == AssetClass.OPTION
    assert pos.avg_price == pytest.approx(0.41)
    assert pos.market_value == pytest.approx(45.0)


# ── orders ────────────────────────────────────────────────────────────────


async def test_single_leg_option_limit_order():
    broker, fake = await _connected()
    result = await broker.place_order(_proposal())
    [trade] = fake.placed
    assert trade.contract.symbol == "TLT" and trade.contract.strike == 81.0
    assert trade.contract.lastTradeDateOrContractMonth == "20270108"
    assert trade.order.action == "BUY" and trade.order.orderType == "LMT"
    assert float(trade.order.lmtPrice) == 0.42 and trade.order.account == "DU1234567"
    assert trade.order.tif == "DAY" and trade.order.outsideRth is False
    assert result.id == "oid-1-10"
    assert result.status == OrderStatus.SUBMITTED


async def test_credit_spread_becomes_negative_bag_price():
    broker, fake = await _connected()
    legs = ["SPY270115P00580000", "SPY270115P00575000"]
    await broker.place_order(
        _proposal(
            symbol=legs[0], legs=legs, limit_price=0.85, estimated_cost=-85.0,
            est_cost_usd=-85.0, signal_values={"leg_sides": {legs[0]: "sell", legs[1]: "buy"}},
        )
    )
    [trade] = fake.placed
    assert trade.contract.secType == "BAG"
    assert [leg.action for leg in trade.contract.comboLegs] == ["SELL", "BUY"]
    assert float(trade.order.lmtPrice) == -0.85


async def test_orders_listed_and_cancelled_by_perm_id():
    broker, fake = await _connected()
    placed = await broker.place_order(_proposal())
    done = Trade(
        contract=Option("XLE", "20270122", 60.5, "P"),
        order=Order(permId=777),  # placed outside the bot: no API orderId
        orderStatus=IBOrderStatus(status="Filled", filled=1, avgFillPrice=1.41),
    )
    fake.completed = [done]
    orders = {o.id: o for o in await broker.get_orders()}
    assert orders["777"].status == OrderStatus.FILLED
    assert orders["777"].avg_fill_price == 1.41
    assert orders["777"].raw["symbol"] == "XLE270122P00060500"
    assert placed.id == "oid-1-10"
    assert await broker.cancel_order(placed.id)
    assert fake.canceled == [555000]


async def test_rejected_order_raises():
    broker, fake = await _connected()
    original = fake.placeOrder

    def reject(contract, order):
        trade = original(contract, order)
        trade.orderStatus.status = "Inactive"
        return trade

    fake.placeOrder = reject
    with pytest.raises(RuntimeError, match="rejected"):
        await broker.place_order(_proposal())


async def test_unanswered_completed_orders_request_does_not_hang(monkeypatch):
    import asyncio

    import app.brokers.ibkr_broker as mod

    monkeypatch.setattr(mod, "_REQUEST_TIMEOUT_SECONDS", 0.05)
    broker, fake = await _connected()
    await broker.place_order(_proposal())

    async def never():
        await asyncio.Event().wait()

    fake.reqCompletedOrdersAsync = lambda apiOnly: never()
    orders = await asyncio.wait_for(broker.get_orders(), 2)
    assert [o.id for o in orders] == ["oid-1-10"]
    # second call skips the unanswered request instead of waiting again
    calls = []
    fake.reqCompletedOrdersAsync = lambda apiOnly: calls.append(1) or never()
    await asyncio.wait_for(broker.get_orders(), 2)
    assert calls == []


async def test_unanswered_account_request_raises_timeout(monkeypatch):
    import asyncio

    import app.brokers.ibkr_broker as mod

    monkeypatch.setattr(mod, "_REQUEST_TIMEOUT_SECONDS", 0.05)
    broker, fake = await _connected()

    async def never(account):
        await asyncio.Event().wait()

    fake.accountSummaryAsync = never
    with pytest.raises(TimeoutError, match="account summary"):
        await broker.get_account()


async def test_fill_learned_from_executions_when_order_requests_are_unanswered():
    from datetime import datetime, timezone

    broker, fake = await _connected()
    # Order placed by an earlier process: not in ib.trades(), only a fill.
    fake.executions = [
        SimpleNamespace(
            contract=Option("TSLA", "20270108", 420.0, "C"),
            execution=SimpleNamespace(
                orderId=15, clientId=1, permId=99, cumQty=1, avgPrice=3.7,
                time=datetime(2026, 12, 22, 15, 44, 59, tzinfo=timezone.utc),
            ),
        )
    ]
    orders = {o.id: o for o in await broker.get_orders()}
    o = orders["oid-1-15"]
    assert o.status == OrderStatus.FILLED
    assert o.filled_qty == 1 and o.avg_fill_price == 3.7
    assert o.raw["symbol"] == "TSLA270108C00420000"
    assert o.raw["filled_at"].startswith("2026-12-22T15:44:59")


async def test_close_position_does_not_stack_sell_orders():
    # The exit loop re-asks every few seconds. During a stuck Gateway session
    # it sent 13 sells for one contract; had they filled, 12 would be short.
    broker, fake = await _connected()
    fake.items = [SimpleNamespace(
        contract=Option("TLT", "20270108", 81.0, "C", "SMART", "100", "USD"),
        position=1.0, marketPrice=0.45, averageCost=41.0, unrealizedPNL=4.0, realizedPNL=0.0,
    )]
    assert await broker.close_position("TLT270108C00081000") is not None
    assert await broker.close_position("TLT270108C00081000") is None
    assert len(fake.placed) == 1
    fake.placed[0].orderStatus.status = "Cancelled"      # not working any more: may retry
    assert await broker.close_position("TLT270108C00081000") is not None


async def test_auction_orders_buy_at_the_close_and_sell_at_the_open():
    from app.brokers.ibkr_broker import _build_order
    from app.models.domain import AssetClass, OrderProposal, OrderType, Side

    buy = _build_order(OrderProposal(
        symbol="DNA", asset_class=AssetClass.STOCK, side=Side.BUY, qty=446, order_type=OrderType.MARKET_ON_CLOSE,
        estimated_cost=2995, estimated_max_loss=300, reason="t", risk_score=0.1), "ACCT")
    assert (buy.orderType, buy.tif, buy.action, buy.totalQuantity, buy.outsideRth) == ("MOC", "DAY", "BUY", 446, False)

    broker, fake = await _connected()
    fake.items = [SimpleNamespace(contract=Stock("DNA", "SMART", "USD"), position=446.0, marketPrice=6.7,
                                  averageCost=6.7, unrealizedPNL=0.0, realizedPNL=0.0)]
    assert await broker.close_position("DNA", at_open=True) is not None
    order = fake.placed[0].order
    assert (order.orderType, order.tif, order.action, order.totalQuantity) == ("MKT", "OPG", "SELL", 446)
    assert await broker.close_position("DNA") is None             # still working: no second sell


async def test_orders_from_before_a_restart_are_listed_once_with_their_fill():
    from datetime import datetime, timezone

    broker, fake = await _connected()
    contract = Option("TSLA", "20270108", 420.0, "C")

    def completed(**ids):
        return Trade(contract=contract, order=Order(action="BUY", orderType="LMT", lmtPrice=3.8, **ids),
                     orderStatus=IBOrderStatus(status="Filled"))  # IBKR gives no fill size or price here

    fake.completed = [completed(permId=99), completed(permId=100, orderId=16, clientId=1)]
    fake.executions = [
        SimpleNamespace(contract=contract, execution=SimpleNamespace(
            orderId=oid, clientId=1, permId=perm, cumQty=1, avgPrice=price, side="BOT",
            time=datetime(2026, 12, 22, 15, 44, tzinfo=timezone.utc)))
        for oid, perm, price in ((15, 99, 3.7), (16, 100, 3.6))
    ]
    orders = {o.id: o for o in await broker.get_orders()}
    assert set(orders) == {"oid-1-15", "oid-1-16"}
    assert {i: (o.status, o.filled_qty, o.avg_fill_price) for i, o in orders.items()} == {
        "oid-1-15": (OrderStatus.FILLED, 1, 3.7), "oid-1-16": (OrderStatus.FILLED, 1, 3.6)}
    assert all(o.raw["side"] == "buy" and o.raw["limit_price"] == 3.8 for o in orders.values())
