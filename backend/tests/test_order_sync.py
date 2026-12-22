from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.brokers.base import BrokerOrder
from app.database.models import OrderRow
from app.database.session import session_factory
from app.models.domain import OrderStatus
from app.services.order_sync import sync_orders

NOW = datetime(2026, 12, 21, 19, 0, tzinfo=timezone.utc)


class _Broker:
    name = "alpaca_paper"

    def __init__(self, listed: list[BrokerOrder], lookup: dict[str, BrokerOrder] | None = None):
        self.listed = listed
        self.lookup = lookup or {}

    async def get_orders(self):
        return self.listed

    async def get_order(self, order_id: str):
        if order_id not in self.lookup:
            raise LookupError(order_id)
        return self.lookup[order_id]


async def _add(order_id: str, *, age: timedelta, status: str = "submitted", account="alpaca_paper"):
    async with session_factory()() as s:
        s.add(
            OrderRow(
                id=order_id, account=account, symbol="TLT270108C00081000",
                asset_class="option", side="buy", qty=1, order_type="limit",
                limit_price=0.42, status=status, broker_order_id=order_id,
                submitted_at=NOW - age,
            )
        )
        await s.commit()


async def _row(order_id: str) -> OrderRow:
    async with session_factory()() as s:
        return (await s.execute(select(OrderRow).where(OrderRow.id == order_id))).scalar_one()


async def test_fill_from_broker_is_written_back(db):
    await _add("a", age=timedelta(minutes=5))
    filled = BrokerOrder("a", OrderStatus.FILLED, 1, 0.41, {"filled_at": "2026-12-21T18:58:00Z"})
    result = await sync_orders(_Broker([filled]), now=NOW)
    row = await _row("a")
    assert result["updated"] == 1
    assert row.status == "filled"
    assert row.filled_qty == 1
    assert row.avg_fill_price == 0.41
    assert row.filled_at is not None


async def test_unlisted_order_is_looked_up_individually(db):
    await _add("old", age=timedelta(days=30))
    canceled = BrokerOrder("old", OrderStatus.CANCELED, 0, None, {})
    await sync_orders(_Broker([], {"old": canceled}), now=NOW)
    assert (await _row("old")).status == "canceled"


async def test_stale_order_missing_at_broker_is_closed_out(db):
    await _add("ghost", age=timedelta(days=5))
    await _add("fresh", age=timedelta(hours=1))
    result = await sync_orders(_Broker([]), now=NOW)
    ghost, fresh = await _row("ghost"), await _row("fresh")
    assert result["stale"] == 1
    assert ghost.status == "canceled"
    assert ghost.rejection_reason == "stale_not_at_broker"
    assert fresh.status == "submitted"


async def test_other_accounts_and_finished_orders_untouched(db):
    await _add("ibkr-row", age=timedelta(days=9), account="ibkr_paper")
    await _add("done", age=timedelta(days=9), status="filled")
    await sync_orders(_Broker([]), now=NOW)
    assert (await _row("ibkr-row")).status == "submitted"
    assert (await _row("done")).status == "filled"


async def test_local_paper_broker_is_skipped():
    class Paper:
        name = "paper"

    assert (await sync_orders(Paper(), now=NOW)) == {"skipped": True}


async def test_rows_beyond_lookup_cap_are_not_marked_stale(db, monkeypatch):
    import app.services.order_sync as mod

    monkeypatch.setattr(mod, "_MAX_LOOKUPS_PER_SYNC", 1)
    await _add("x1", age=timedelta(days=9))
    await _add("x2", age=timedelta(days=9))
    result = await sync_orders(_Broker([]), now=NOW)
    statuses = sorted([(await _row("x1")).status, (await _row("x2")).status])
    assert result["lookups"] == 1
    assert statuses == ["canceled", "submitted"]


async def test_fill_smaller_than_order_qty_is_partial(db):
    async with session_factory()() as s:
        s.add(OrderRow(id="p", account="alpaca_paper", symbol="X", asset_class="option",
                       side="buy", qty=3, order_type="limit", status="submitted",
                       broker_order_id="p", submitted_at=NOW))
        await s.commit()
    await sync_orders(_Broker([BrokerOrder("p", OrderStatus.FILLED, 1, 2.0, {})]), now=NOW)
    assert (await _row("p")).status == "partially_filled"
