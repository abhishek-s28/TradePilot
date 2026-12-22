"""Strike selection: real deltas from the chain, no placeholder deltas."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.data.alpaca_provider import (
    AlpacaMarketDataProvider,
    _bs_price,
    _estimate_delta,
    _implied_vol,
    _years_to_expiry,
)
from app.models.domain import OptionContract, OptionRight, Quote
from app.strategies.alpaca_auto import _select_option


def test_implied_vol_recovers_the_volatility_used_to_price():
    price = _bs_price(100.0, 105.0, 30 / 365, OptionRight.CALL, 0.42)
    assert _implied_vol(price, 100.0, 105.0, 30 / 365, OptionRight.CALL) == pytest.approx(0.42, abs=1e-4)


def test_implied_vol_rejects_price_below_intrinsic():
    # A put $117 in the money can't be worth $100.
    assert _implied_vol(100.0, 308.0, 425.0, 30 / 365, OptionRight.PUT) is None


def test_delta_reflects_moneyness():
    T = 30 / 365
    atm = _estimate_delta(100.0, 100.0, T, OptionRight.CALL, price=4.0)
    assert 0.45 < atm < 0.60
    deep_itm_put = _estimate_delta(308.0, 425.0, T, OptionRight.PUT, price=118.0)
    assert deep_itm_put < -0.80
    far_otm_call = _estimate_delta(100.0, 140.0, T, OptionRight.CALL, price=0.05)
    assert far_otm_call < 0.05


def test_zero_dte_still_gets_a_delta():
    now = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    expiry = datetime(2026, 12, 22, tzinfo=timezone.utc)
    T = _years_to_expiry(expiry, now)
    assert T == pytest.approx(5 / (365 * 24))
    assert _estimate_delta(100.0, 100.0, T, OptionRight.CALL, price=0.6) is not None


def _contract(strike, delta, bid, ask, right=OptionRight.PUT, days=35):
    return OptionContract(
        symbol=f"JPM270122{'P' if right == OptionRight.PUT else 'C'}{int(strike * 1000):08d}",
        underlying="JPM",
        expiration=datetime.now(timezone.utc) + timedelta(days=days),
        strike=strike,
        right=right,
        bid=bid,
        ask=ask,
        open_interest=500,
        delta=delta,
    )


class _Market:
    def __init__(self, chain):
        self.chain = chain

    async def get_options_chain(self, underlying, expiration=None, **window):
        return self.chain


async def test_deep_itm_tight_spread_contract_is_not_picked():
    # The live failure: JPM ~$308, a $425 put (deep ITM, tight % spread)
    # was chosen for a 0.35-0.60 delta band.
    chain = [
        _contract(425.0, -0.99, 118.80, 119.40),
        _contract(305.0, -0.45, 8.90, 9.30),
    ]
    picked = await _select_option(_Market(chain), "JPM", OptionRight.PUT, 0.35, 0.60, min_dte=30, max_dte=45)
    assert picked is not None and picked.strike == 305.0


async def test_contracts_without_delta_are_skipped():
    chain = [_contract(425.0, None, 118.80, 119.40)]
    assert await _select_option(_Market(chain), "JPM", OptionRight.PUT, 0.35, 0.60, min_dte=30, max_dte=45) is None


def _provider(pages, snapshots, spot=308.0):
    """AlpacaMarketDataProvider wired to fakes. pages: list of contract
    lists, one per page. Records the requests it receives."""
    provider = object.__new__(AlpacaMarketDataProvider)
    seen = SimpleNamespace(contract_reqs=[], chain_reqs=[])

    def get_option_contracts(req):
        seen.contract_reqs.append(req)
        i = len(seen.contract_reqs) - 1
        return SimpleNamespace(
            option_contracts=pages[i],
            next_page_token=f"p{i + 1}" if i + 1 < len(pages) else None,
        )

    def get_option_chain(req):
        seen.chain_reqs.append(req)
        return {k: v for k, v in snapshots.items()}

    provider._trading = SimpleNamespace(get_option_contracts=get_option_contracts)
    provider._option_data = SimpleNamespace(get_option_chain=get_option_chain)

    async def get_quote(symbol):
        return Quote(symbol=symbol, bid=spot - 0.1, ask=spot + 0.1, last=spot,
                     timestamp=datetime.now(timezone.utc))

    provider.get_quote = get_quote
    return provider, seen


def _meta(sym, right, strike, expiry):
    return SimpleNamespace(symbol=sym, type=right, strike_price=strike,
                           expiration_date=expiry, open_interest=900)


def _snap(bid, ask, delta=None):
    return SimpleNamespace(
        latest_quote=SimpleNamespace(bid_price=bid, ask_price=ask),
        greeks=SimpleNamespace(delta=delta) if delta is not None else None,
    )


async def test_chain_computes_delta_from_the_stock_price():
    expiry = date.today() + timedelta(days=35)
    provider, _ = _provider(
        [[_meta("JPM_ITM", "put", 425.0, expiry), _meta("JPM_ATM", "put", 305.0, expiry)]],
        {"JPM_ITM": _snap(118.8, 119.4), "JPM_ATM": _snap(8.9, 9.3)},
    )
    chain = await provider._fetch_options_chain(
        "JPM", datetime.combine(expiry, datetime.min.time(), tzinfo=timezone.utc), 0.0)
    deltas = {c.symbol: c.delta for c in chain}
    assert deltas["JPM_ITM"] < -0.80
    assert -0.55 < deltas["JPM_ATM"] < -0.35


async def test_chain_prefers_alpaca_greeks_when_present():
    expiry = date.today() + timedelta(days=35)
    provider, _ = _provider([[_meta("X", "call", 300.0, expiry)]], {"X": _snap(9.0, 9.2, delta=0.57)})
    chain = await provider._fetch_options_chain(
        "JPM", datetime.combine(expiry, datetime.min.time(), tzinfo=timezone.utc), 0.0)
    assert chain[0].delta == 0.57


async def test_chain_reads_every_page_and_bounds_strikes_by_price():
    expiry = date.today() + timedelta(days=20)
    page1 = [_meta(f"C{k}", "call", float(k), expiry) for k in range(250, 350)]
    page2 = [_meta(f"P{k}", "put", float(k), expiry) for k in range(250, 350)]
    provider, seen = _provider([page1, page2], {})
    chain = await provider._fetch_options_chain("JPM", None, 0.0)
    assert len(chain) == 200
    assert {c.right for c in chain} == {OptionRight.CALL, OptionRight.PUT}
    first = seen.contract_reqs[0]
    assert float(first.strike_price_gte) == pytest.approx(308.0 * 0.8)
    assert float(first.strike_price_lte) == pytest.approx(308.0 * 1.2)
    assert first.limit == 10000
    assert seen.contract_reqs[1].page_token == "p1"


def test_weekly_filter_keeps_holiday_thursday_and_drops_dailies():
    from app.data.alpaca_provider import _weekly_expirations_only

    days = [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24),  # holiday week: Thu
            date(2026, 12, 28), date(2026, 12, 31),                                          # holiday week: Thu
            date(2027, 1, 4), date(2027, 1, 8)]                                              # normal: Fri
    kept = {c.expiration_date for c in _weekly_expirations_only([_meta(str(d), "call", 1.0, d) for d in days])}
    assert kept == {date(2026, 12, 24), date(2026, 12, 31), date(2027, 1, 8)}
