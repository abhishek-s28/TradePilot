"""Reconcile the local order ledger with the broker.

Orders are journaled at submit time and never touched again unless something
syncs them. Without this, rows sit in `submitted` forever: risk limits read
stale state, and the UI shows fills that happened (or didn't) incorrectly.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.brokers.base import BrokerOrder
from app.core.logging import get_logger
from app.database.models import OrderRow
from app.database.session import session_factory
from app.models.domain import OrderStatus

log = get_logger(__name__)

_ACTIVE = (
    OrderStatus.PENDING.value,
    OrderStatus.SUBMITTED.value,
    OrderStatus.PARTIALLY_FILLED.value,
)
# Individual lookups per sync, so a backlog never bursts the broker API.
_MAX_LOOKUPS_PER_SYNC = 20


async def sync_orders(
    broker: Any,
    *,
    stale_after: timedelta = timedelta(days=2),
    now: datetime | None = None,
) -> dict:
    """Update active local order rows from broker state. Returns counts."""
    if getattr(broker, "name", "paper") == "paper":
        return {"skipped": True}
    now = now or datetime.now(timezone.utc)
    try:
        recent = await broker.get_orders()
    except Exception as exc:  # noqa: BLE001
        log.warning("order_sync.list_failed", broker=broker.name, error=str(exc))
        return {"skipped": True, "error": str(exc)}
    by_id = {o.id: o for o in recent}

    updated = stale = unchanged = lookups = 0
    async with session_factory()() as s:
        res = await s.execute(
            select(OrderRow).where(
                OrderRow.account == broker.name,
                OrderRow.status.in_(_ACTIVE),
            )
        )
        for row in res.scalars().all():
            key = row.broker_order_id or row.id
            order = by_id.get(key)
            if order is None and hasattr(broker, "get_order"):
                if lookups >= _MAX_LOOKUPS_PER_SYNC:
                    # Not checked this round; never call a row stale unseen.
                    unchanged += 1
                    continue
                lookups += 1
                try:
                    order = await broker.get_order(key)
                except Exception:  # noqa: BLE001 - not found / transient
                    order = None
            if order is not None:
                if _apply(row, order, now):
                    updated += 1
                else:
                    unchanged += 1
                continue
            submitted_at = _aware(row.submitted_at) if row.submitted_at else None
            if submitted_at is not None and now - submitted_at > stale_after:
                row.status = OrderStatus.CANCELED.value
                row.rejection_reason = "stale_not_at_broker"
                stale += 1
        await s.commit()

    if updated or stale:
        log.info("order_sync.done", broker=broker.name, updated=updated, stale=stale)
    return {"updated": updated, "stale": stale, "unchanged": unchanged, "lookups": lookups}


def _apply(row: OrderRow, order: BrokerOrder, now: datetime) -> bool:
    changed = (
        row.status != order.status.value
        or (row.filled_qty or 0) != order.filled_qty
        or row.avg_fill_price != order.avg_fill_price
    )
    if not changed:
        return False
    row.status = order.status.value
    if (
        order.status == OrderStatus.FILLED
        and row.qty
        and 0 < order.filled_qty < row.qty
    ):
        row.status = OrderStatus.PARTIALLY_FILLED.value
    row.filled_qty = order.filled_qty
    row.avg_fill_price = order.avg_fill_price
    if order.status == OrderStatus.FILLED and row.filled_at is None:
        row.filled_at = _filled_at(order) or now
    reason = _reason(order)
    if reason:
        row.rejection_reason = reason
    return True


def _filled_at(order: BrokerOrder) -> datetime | None:
    raw = order.raw or {}
    value = raw.get("filled_at")
    if not value:
        return None
    try:
        return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def _reason(order: BrokerOrder) -> str | None:
    raw = order.raw or {}
    for key in ("rejection_reason", "reject_reason", "failed_reason"):
        if raw.get(key):
            return str(raw[key])
    return None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
