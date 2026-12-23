"""The small-account strategy: one S&P 500 fund purchase, never sold."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.auto_trade import loop as loop_module
from app.models.domain import AssetClass, OrderType, Quote
from app.risk.manager import AccountSnapshot, RiskConfig, RiskManager, RiskState
from app.services.offline_alert import OfflineAlert
from app.strategies import index_hold as ih
from app.strategies.swing_dip import NY

CLOSING = datetime(2026, 9, 16, 15, 45, tzinfo=NY)
LIMITS = RiskConfig(max_trade_loss_usd=500.0, max_daily_loss_usd=1500.0)
SMALL = AccountSnapshot(cash=500.0, equity=500.0, buying_power=500.0)


class _Market:
    def __init__(self, bid=85.49, ask=85.50):
        self.bid, self.ask = bid, ask

    async def get_quotes(self, symbols):
        assert symbols == [ih.SYMBOL]
        return {ih.SYMBOL: Quote(symbol=ih.SYMBOL, bid=self.bid, ask=self.ask, last=self.bid, bid_size=1, ask_size=1,
                                 timestamp=datetime.now(timezone.utc))}


def _held(symbol, asset_class=AssetClass.STOCK):
    return SimpleNamespace(symbol=symbol, qty=23, current_price=265.0, avg_price=265.0, asset_class=asset_class,
                           unrealized_pnl=-3000.0, opened_at=datetime(2026, 9, 1, tzinfo=timezone.utc))


async def _find(market=None, account=SMALL, positions=(), now=CLOSING, **kw):
    return await ih.index_proposals(market or _Market(), account, list(positions), LIMITS, now=now, **kw)


async def test_buys_whole_shares_with_the_budget_and_passes_the_risk_checks():
    [order] = await _find(auctions=True)
    assert (order.symbol, order.qty, order.order_type) == ("SPYM", 5, OrderType.MARKET_ON_CLOSE)
    assert order.est_cost_usd == order.max_risk_usd <= 490
    small = replace(LIMITS, max_trade_pct_equity=1.0, max_total_exposure_pct_equity=1.0)
    decision = RiskManager().evaluate_order(order, SMALL, [], RiskState(market_session="regular"), small)
    assert decision.approved, decision.reasons

    [late] = await _find(auctions=True, now=CLOSING.replace(minute=55))
    assert late.order_type is None and late.limit_price == 85.54      # too late for the auction


async def test_buys_once_and_waits_for_other_shares_to_be_sold():
    assert await _find(positions=[_held("SPYM")]) == []
    assert await _find(positions=[_held("IWM")]) == []
    assert len(await _find(positions=[_held("SPY270115C00700000", AssetClass.OPTION)])) == 1


async def test_no_order_when_off_pending_early_or_badly_quoted():
    assert await _find(disabled={"index_hold"}) == []
    assert await _find(blocked={"SPYM"}) == []
    assert await _find(now=CLOSING.replace(hour=11)) == []
    assert await _find(_Market(bid=80.0)) == [] and await _find(_Market(bid=0.0)) == []


async def test_the_whole_cost_has_to_fit_the_trade_loss_limit():
    [order] = await _find(account=replace(SMALL, equity=9_000.0, buying_power=9_000.0))
    assert order.est_cost_usd <= 500.0                             # no stop-loss, so cost is the risk


async def test_never_sold_not_even_after_a_big_fall():
    hold = loop_module._OVERNIGHT_REGISTRY["index_hold"]
    assert hold.holds_overnight                                     # skips the end-of-day exit
    assert await hold.exit_reason(_held("SPYM"), None) is None
    assert await hold.should_exit(_held("SPYM"), None, None) is False


async def test_offline_alert_waits_repeats_hourly_and_stays_quiet_after_hours():
    clock, sent = [0.0], []

    async def notify():
        sent.append(clock[0])

    alert = OfflineAlert(notify=notify, clock=lambda: clock[0])
    for minute in range(0, 90):
        clock[0] = minute * 60.0
        await alert.offline(CLOSING.replace(hour=11, minute=0) + timedelta(minutes=minute))
    assert sent == [300.0, 3900.0]

    alert.online()
    clock[0] += 60
    assert not await alert.offline(CLOSING)                         # a new outage starts its own five minutes
    clock[0] += 299
    assert not await alert.offline(CLOSING.replace(hour=17))        # after the close
    clock[0] += 60
    assert not await alert.offline(CLOSING.replace(hour=6))
    clock[0] += 60
    assert await alert.offline(CLOSING)


async def test_offline_alert_failure_does_not_reach_the_bot():
    clock = [0.0]

    async def broken():
        raise OSError("no notification centre")

    alert = OfflineAlert(notify=broken, clock=lambda: clock[0])
    await alert.offline(CLOSING)
    clock[0] = 300.0
    assert await alert.offline(CLOSING)
