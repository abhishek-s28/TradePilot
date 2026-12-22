from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.brokers.base import BrokerOrder
from app.core.settings import TradingMode
from app.models.domain import AssetClass, OrderStatus, Position


@pytest.fixture
def patch_settings(monkeypatch):
    def _patch(**overrides):
        from app.core.settings import get_settings

        settings = get_settings()
        for key, value in overrides.items():
            monkeypatch.setattr(settings, key, value)

    return _patch


async def test_auto_loop_skips_when_db_auto_trading_disabled(db, patch_settings):
    patch_settings(trading_mode=TradingMode.AUTO)

    from app.auto_trade.loop import AutoTradeLoop

    result = await AutoTradeLoop().scan_and_trade()
    assert result == {"skipped": True, "reason": "auto_trading_disabled_or_kill_switch"}


async def test_live_boot_disables_existing_auto_trading_without_clearing_kill_switch(
    db,
    patch_settings,
):
    patch_settings(
        broker="alpaca",
        alpaca_trading_paper=False,
        live_trading_enabled=True,
        live_trading_unlocked=True,
        trading_mode=TradingMode.AUTO,
    )

    from app.database.models import RiskSettings
    from app.database.session import session_factory
    from app.main import _bootstrap_settings

    async with session_factory()() as session:
        session.add(RiskSettings(auto_trading_enabled=True, kill_switch_active=True))
        await session.commit()

    await _bootstrap_settings()

    async with session_factory()() as session:
        res = await session.execute(select(RiskSettings).limit(1))
        row = res.scalar_one()

    assert row.auto_trading_enabled is False
    assert row.kill_switch_active is True


async def test_risk_halt_persists_kill_switch_and_disables_auto(db):
    from app.auto_trade.loop import AutoTradeLoop
    from app.database.models import RiskSettings, SystemEvent
    from app.database.session import session_factory

    async with session_factory()() as session:
        session.add(RiskSettings(auto_trading_enabled=True, kill_switch_active=False))
        await session.commit()

    await AutoTradeLoop()._persist_risk_halt(-101.0, "daily_loss_limit_hit", "ibkr_paper")

    async with session_factory()() as session:
        row = (await session.execute(select(RiskSettings).limit(1))).scalar_one()
        events = (
            await session.execute(
                select(SystemEvent).where(SystemEvent.kind == "risk_halt_persisted")
            )
        ).scalars().all()

    assert row.auto_trading_enabled is False
    assert row.kill_switch_active is True
    assert len(events) == 1


class _LosingBroker:
    """Holds one share position that is far past every stop."""

    def __init__(self, name="ibkr_paper"):
        self.name, self.closed = name, []

    async def get_account(self):
        return SimpleNamespace(model_dump=lambda: {})

    async def get_positions(self):
        return [Position(symbol="SPY", asset_class=AssetClass.STOCK, qty=10, avg_price=100.0, current_price=40.0,
                         unrealized_pnl=-600.0, opened_at=datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc))]

    async def close_position(self, symbol):
        self.closed.append(symbol)
        return BrokerOrder("c", OrderStatus.SUBMITTED, 0, None, {})


@pytest.fixture
async def halted(db, patch_settings, monkeypatch):
    """A bot that has just hit its daily loss limit on ibkr_paper."""
    from app.auto_trade import loop
    from app.database.models import RiskSettings
    from app.database.session import session_factory

    patch_settings(trading_mode=TradingMode.AUTO)
    broker = _LosingBroker()

    async def get_broker():
        return broker

    async def get_provider():
        return None

    monkeypatch.setattr(loop, "get_broker", get_broker)
    monkeypatch.setattr(loop, "get_provider", get_provider)
    async with session_factory()() as session:
        session.add(RiskSettings(auto_trading_enabled=True))
        await session.commit()
    bot = loop.AutoTradeLoop()
    await bot._persist_risk_halt(-1600.0, "daily_loss_limit_hit", "ibkr_paper")
    return SimpleNamespace(bot=bot, broker=broker)


async def test_loss_halt_blocks_new_trades_but_keeps_exits(halted):
    assert (await halted.bot.scan_and_trade())["reason"] == "auto_trading_disabled_or_kill_switch"
    assert (await halted.bot.exit_check())["closed"] == 1
    assert halted.broker.closed == ["SPY"]


async def test_loss_halt_exits_survive_a_paper_restart(halted):
    from app.main import _bootstrap_settings

    await _bootstrap_settings()
    assert (await halted.bot.scan_and_trade())["skipped"] is True
    assert (await halted.bot.exit_check())["closed"] == 1


@pytest.mark.parametrize("stop", ["kill_switch", "disable", "settings", "live_restart"])
async def test_switching_automation_off_stops_exits_even_after_a_loss_halt(halted, patch_settings, stop):
    from app.api.v1 import auto_trading, risk
    from app.main import _bootstrap_settings

    if stop == "kill_switch":
        await risk.kill_switch(active=True)
    elif stop == "disable":
        await auto_trading.disable()
    elif stop == "settings":
        await risk.update_settings(risk.RiskUpdate(auto_trading_enabled=False))
    else:
        patch_settings(broker="alpaca", alpaca_trading_paper=False, live_trading_enabled=True,
                       live_trading_unlocked=True)
        await _bootstrap_settings()
    assert (await halted.bot.exit_check())["skipped"] is True
    assert halted.broker.closed == []


async def test_loss_halt_never_sells_on_a_different_account(halted):
    halted.broker.name = "ibkr_live"
    assert (await halted.bot.exit_check())["reason"] == "loss_halt_on_other_account"
    assert halted.broker.closed == []


async def test_exits_stay_off_when_trading_was_never_halted(db, patch_settings):
    patch_settings(trading_mode=TradingMode.AUTO)
    from app.auto_trade.loop import AutoTradeLoop

    assert (await AutoTradeLoop().exit_check())["reason"] == "auto_trading_disabled_or_kill_switch"
