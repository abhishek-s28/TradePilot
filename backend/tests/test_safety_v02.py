"""v0.2 safety rules: real quotes only, and percent-of-equity sizing."""
from __future__ import annotations

from types import SimpleNamespace

from app.auto_trade.quote_guard import check_option_quotes, round_to_tick
from app.models.domain import AssetClass, Side
from app.risk.manager import (
    AccountSnapshot,
    OrderProposal,
    Position,
    RiskConfig,
    RiskManager,
    RiskState,
)


class _Quotes:
    def __init__(self, book: dict[str, tuple[float, float]]):
        self.book = book

    async def get_option_quote(self, symbol: str):
        bid, ask = self.book.get(symbol, (0.0, 0.0))
        return SimpleNamespace(bid=bid, ask=ask)


def _option(**kw) -> OrderProposal:
    data = dict(
        strategy_name="weekly_momentum",
        legs=["TLT270108C00081000"],
        symbol="TLT270108C00081000",
        underlying="TLT",
        asset_class=AssetClass.OPTION,
        side=Side.BUY,
        qty=1,
        max_risk_usd=42.5,
        est_cost_usd=42.5,
        option_premium_per_contract=42.5,
        limit_price=0.43,
        signal_values={},
        confidence=0.72,
    )
    data.update(kw)
    return OrderProposal(**data)


# ── quote guard ───────────────────────────────────────────────────────────


async def test_rejects_option_without_real_quote():
    check = await check_option_quotes(_option(), _Quotes({}), max_spread_pct=0.25)
    assert not check.ok
    assert check.reason.startswith("no_real_quote")


async def test_rejects_one_sided_quote():
    quotes = _Quotes({"TLT270108C00081000": (0.0, 0.45)})
    check = await check_option_quotes(_option(), quotes, max_spread_pct=0.25)
    assert not check.ok


async def test_rejects_wide_spread():
    quotes = _Quotes({"TLT270108C00081000": (0.30, 0.60)})  # 67% of mid
    check = await check_option_quotes(_option(), quotes, max_spread_pct=0.25)
    assert not check.ok
    assert check.reason.startswith("spread_too_wide")


async def test_rejects_options_too_cheap_to_cover_commission():
    quotes = _Quotes({"TLT270108C00081000": (0.42, 0.43)})
    check = await check_option_quotes(_option(), quotes, max_spread_pct=0.03, min_price=1.0)
    assert not check.ok
    assert check.reason.startswith("option_too_cheap")


async def test_reprices_single_leg_buy_from_live_quote():
    quotes = _Quotes({"TLT270108C00081000": (0.40, 0.44)})
    check = await check_option_quotes(_option(limit_price=1.50), quotes, max_spread_pct=0.25)
    assert check.ok
    p = check.proposal
    # mid 0.42 + 25% of half-spread 0.02 → 0.425 → floor to 0.42
    assert p.limit_price == 0.42
    assert p.est_cost_usd == 42.0
    assert p.max_risk_usd == 42.0
    assert p.signal_values["quote_bid"] == 0.40
    assert p.signal_values["strategy_limit_price"] == 1.50


async def test_limit_never_above_ask_and_on_tick():
    quotes = _Quotes({"X": (3.10, 3.30)})
    check = await check_option_quotes(
        _option(legs=["X"], symbol="X"), quotes, max_spread_pct=0.25
    )
    assert check.ok
    assert 3.10 <= check.proposal.limit_price <= 3.30
    assert round(check.proposal.limit_price / 0.05, 6).is_integer()


async def test_multi_leg_requires_quotes_on_every_leg_but_keeps_net_price():
    legs = ["A", "B"]
    missing = await check_option_quotes(
        _option(legs=legs, symbol="A", limit_price=0.80), _Quotes({"A": (1.0, 1.1)}), 0.25
    )
    assert not missing.ok
    both = await check_option_quotes(
        _option(legs=legs, symbol="A", limit_price=0.80),
        _Quotes({"A": (1.0, 1.1), "B": (0.2, 0.22)}),
        0.25,
    )
    assert both.ok
    assert both.proposal.limit_price == 0.80


async def test_stock_proposals_pass_through():
    stock = _option(asset_class=AssetClass.STOCK, legs=[], symbol="AAPL")
    check = await check_option_quotes(stock, _Quotes({}), 0.25)
    assert check.ok and check.proposal is stock


def test_round_to_tick():
    assert round_to_tick(0.427) == 0.42
    assert round_to_tick(3.27) == 3.25


# ── sizing ────────────────────────────────────────────────────────────────


def _acct(equity: float) -> AccountSnapshot:
    return AccountSnapshot(cash=equity, equity=equity, buying_power=equity)


def _sized_config() -> RiskConfig:
    return RiskConfig(
        max_trade_loss_usd=500,
        max_option_premium_usd=500,
        max_trade_pct_equity=0.15,
        max_total_exposure_pct_equity=0.50,
    )


def test_rejects_trade_above_pct_of_equity():
    d = RiskManager().evaluate_order(
        _option(est_cost_usd=185.0, max_risk_usd=185.0, option_premium_per_contract=185.0),
        _acct(373.07), [], RiskState(), _sized_config(),
    )
    assert not d.approved
    assert any(r.startswith("trade_size_exceeds_pct_equity") for r in d.reasons)


def test_allows_trade_within_pct_of_equity():
    d = RiskManager().evaluate_order(
        _option(), _acct(373.07), [], RiskState(), _sized_config(),
    )
    assert d.approved, d.reasons


def test_rejects_when_total_exposure_would_exceed_cap():
    # $141 XLE put already open + $42.50 this trade = $183.50 > 50% of $360
    held = Position(
        symbol="XLE270122P00060500", qty=1, avg_price=1.41, current_price=1.41,
        asset_class=AssetClass.OPTION,
    )
    d = RiskManager().evaluate_order(
        _option(), _acct(360.0), [held], RiskState(), _sized_config(),
    )
    assert not d.approved
    assert any(r.startswith("total_exposure_exceeds_pct_equity") for r in d.reasons)


def test_orders_committed_this_cycle_count_toward_exposure():
    state = RiskState(committed_cost_usd=150.0)
    d = RiskManager().evaluate_order(
        _option(), _acct(373.07), [], state, _sized_config(),
    )
    assert not d.approved
    assert any(r.startswith("total_exposure_exceeds_pct_equity") for r in d.reasons)


def test_caps_off_by_default():
    d = RiskManager().evaluate_order(
        _option(est_cost_usd=300.0, max_risk_usd=20.0, option_premium_per_contract=30.0),
        _acct(373.07), [], RiskState(), RiskConfig(),
    )
    assert not any("pct_equity" in r for r in d.reasons)
