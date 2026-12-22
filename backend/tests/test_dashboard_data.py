"""What the dashboard is told: values, bot status, and how much data it uses."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from app.models.domain import AccountSnapshot, AssetClass, Position


@pytest.fixture
async def client(db):
    # Import inside the fixture so the env vars + DB fixture are applied first.
    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def _position(symbol: str, asset_class: AssetClass, qty: int, price: float) -> Position:
    return Position(symbol=symbol, asset_class=asset_class, qty=qty, avg_price=price, current_price=price,
                    unrealized_pnl=0.0, opened_at=datetime.now(timezone.utc))


class _Broker:
    name = "ibkr_paper"

    async def get_account(self):
        return AccountSnapshot(cash=1.0, equity=2.0, buying_power=1.0, positions_value=1.0, daily_pnl=-3.0)

    async def get_positions(self):
        return [_position("AAPL270122P00330000", AssetClass.OPTION, 1, 4.12),
                _position("SPY", AssetClass.STOCK, 10, 50.0)]


@pytest.fixture
def broker(monkeypatch):
    from app.api.v1 import auto_trading, portfolio, ws

    async def get_broker():
        return _Broker()

    for module in (auto_trading, portfolio, ws):
        monkeypatch.setattr(module, "get_broker", get_broker)


async def test_position_values_count_100_shares_per_option(client, broker):
    for rows in ((await client.get("/portfolio")).json()["positions"], (await client.get("/positions")).json()):
        assert [round(r["market_value"], 2) for r in rows] == [412.0, 500.0]


async def test_status_counts_todays_orders_on_the_active_account(client, broker):
    from app.database.models import OrderRow
    from app.database.session import session_factory

    now = datetime.now(timezone.utc)
    rows = [("ibkr_paper", "filled", now), ("ibkr_paper", "submitted", now), ("ibkr_paper", "canceled", now),
            ("alpaca_paper", "filled", now), ("ibkr_paper", "filled", now - timedelta(days=2))]
    async with session_factory()() as s:
        for account, status, submitted in rows:
            s.add(OrderRow(account=account, symbol="SPY", asset_class="stock", side="buy", qty=1,
                           order_type="limit", status=status, submitted_at=submitted))
        await s.commit()
    assert (await client.get("/auto-trading/status")).json()["trades_today"] == 2


async def test_live_feed_sends_the_account_and_uses_no_market_data(broker, monkeypatch):
    from app.api.v1 import ws
    from app.data import factory

    async def no_market_data():
        raise AssertionError("the dashboard feed must not use market data requests")

    monkeypatch.setattr(factory, "get_provider", no_market_data)
    sent = []

    class Socket:
        async def accept(self):
            pass

        async def send_text(self, text):
            sent.append(json.loads(text))
            raise ws.WebSocketDisconnect()

    await ws.market_ws(Socket())
    assert not hasattr(ws, "get_provider")
    assert sent[0]["account"]["equity"] == 2.0
    assert "quotes" not in sent[0]


async def test_research_brief_is_shared_for_five_minutes(monkeypatch):
    from app.services import research_service

    clock, built = [1000.0], []

    async def generate(self):
        built.append(clock[0])
        return {"n": len(built)}

    monkeypatch.setattr(research_service.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(research_service.ResearchService, "generate_brief", generate)
    svc = research_service.ResearchService()
    assert [await svc.get_brief(), await svc.get_brief()] == [{"n": 1}, {"n": 1}]
    clock[0] += research_service.BRIEF_TTL_SECONDS
    assert await svc.get_brief() == {"n": 2}


async def test_orders_show_what_was_ordered_newest_first(client, monkeypatch):
    from types import SimpleNamespace

    from app.api.v1 import trading
    from app.brokers.base import BrokerOrder
    from app.brokers.ibkr_broker import _order_details
    from app.database.models import OrderRow
    from app.database.session import session_factory
    from app.models.domain import OrderStatus

    limit = SimpleNamespace(action="BUY", totalQuantity=2.0, orderType="LMT", lmtPrice=4.45, auxPrice=1.7e308, tif="DAY")
    market = SimpleNamespace(action="SELL", totalQuantity=1.0, orderType="MKT", lmtPrice=1.7e308, auxPrice=1.7e308, tif="DAY")

    class Broker(_Broker):
        async def get_orders(self):
            return [
                # Restored after a restart: filled, but IBKR gives no fill details.
                BrokerOrder("old", OrderStatus.FILLED, 0, None, {"symbol": "OLD", **_order_details(limit)}),
                BrokerOrder("exit", OrderStatus.FILLED, 1, 3.0, {"symbol": "EXIT", "filled_at": "2026-12-22T17:00:00+00:00",
                                                                 **_order_details(market)}),
                BrokerOrder("open", OrderStatus.SUBMITTED, 0, None, {"symbol": "OPEN", **_order_details(market)}),
            ]

    async def get_broker():
        return Broker()

    monkeypatch.setattr(trading, "get_broker", get_broker)
    placed = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
    async with session_factory()() as s:
        for account, fill in (("ibkr_paper", 4.1), ("alpaca_paper", 99.0)):
            s.add(OrderRow(account=account, symbol="OLD", asset_class="option", side="buy", qty=2, order_type="limit",
                           limit_price=4.45, status="filled", filled_qty=2, avg_fill_price=fill,
                           broker_order_id="old", submitted_at=placed, filled_at=placed))
        await s.commit()

    rows = (await client.get("/api/v1/orders")).json()
    assert [r["symbol"] for r in rows] == ["OPEN", "EXIT", "OLD"]
    old = rows[2]
    assert (old["side"], old["qty"], old["filled_qty"], old["avg_fill_price"], old["limit_price"]) == ("buy", 2, 2, 4.1, 4.45)
    assert old["submitted_at"] == "2026-12-22T16:00:00+00:00"
    assert (rows[1]["side"], rows[1]["order_type"], rows[1]["limit_price"]) == ("sell", "market", None)


def test_stored_times_are_marked_as_utc():
    from app.utils.time import utc_iso

    assert utc_iso(datetime(2026, 12, 22, 17, 59)) == "2026-12-22T17:59:00+00:00"
    assert utc_iso(None) is None
