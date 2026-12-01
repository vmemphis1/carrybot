"""Ledger accounting, funding accrual and the P&L identity."""

from __future__ import annotations

import pytest

from carrybot.models import FundingRecord, LegFill, Market, Side
from carrybot.sim.funding import funding_payment, match_settlement
from carrybot.sim.ledger import Portfolio, aud_view, risk_free_accrual


def fill(market, side, qty, vwap, *, fee_usdt=0.0, fee_asset="USDT", fee_amount=None, decision_mid=None, fill_mid=None, ts=0):
    decision_mid = vwap if decision_mid is None else decision_mid
    fill_mid = decision_mid if fill_mid is None else fill_mid
    return LegFill(
        fill_id=f"f{ts}{market.value}{side.value}", trade_id="t", market=market, side=side, qty=qty, vwap=vwap,
        decision_ts_ms=ts, fill_ts_ms=ts, decision_mid=decision_mid, fill_mid=fill_mid, predicted_vwap=vwap,
        fee_asset=fee_asset, fee_amount=fee_usdt if fee_amount is None else fee_amount, fee_usdt=fee_usdt,
        predicted_fee_usdt=fee_usdt, spread_impact_usdt=side.sign * (vwap - fill_mid) * qty,
        latency_usdt=side.sign * (fill_mid - decision_mid) * qty, predicted_slippage_usdt=0.0,
        levels_used=1, thin_book=False, stale_book=False, book_age_ms=0, snapshot_ref="s", decision_snapshot_ref="d", leg_index=0,
    )


# ---- funding ---------------------------------------------------------------------


def test_short_receives_positive_funding():
    assert funding_payment(-0.1, 60_000.0, 0.0001) == pytest.approx(0.6)


def test_short_pays_negative_funding():
    assert funding_payment(-0.1, 60_000.0, -0.0002) == pytest.approx(-1.2)


def test_long_pays_positive_funding_and_flat_pays_nothing():
    assert funding_payment(0.1, 60_000.0, 0.0001) == pytest.approx(-0.6)
    assert funding_payment(0.0, 60_000.0, 0.01) == 0.0


def test_match_settlement_tolerates_jitter():
    recs = [FundingRecord("BTCUSDT", 1_000_003, 0.0001, None), FundingRecord("BTCUSDT", 2_000_000, 0.0002, None)]
    assert match_settlement(recs, 1_000_000, 60_000).rate == 0.0001
    assert match_settlement(recs, 3_000_000, 60_000) is None


def test_ledger_books_funding_to_futures_wallet():
    p = Portfolio(initial_usdt=10_000, spot_usdt=5_000, fut_wallet=5_000)
    p.apply_funding(funding_payment(-0.1, 60_000, 0.0001))
    assert p.fut_wallet == pytest.approx(5_000.6) and p.cum_funding == pytest.approx(0.6)


# ---- fills -----------------------------------------------------------------------


def test_spot_buy_fee_in_btc_reduces_btc():
    p = Portfolio(initial_usdt=10_000, spot_usdt=10_000)
    p.apply_fill(fill(Market.SPOT, Side.BUY, 0.1, 60_000, fee_usdt=6.0, fee_asset="BTC", fee_amount=0.0001))
    assert p.spot_btc == pytest.approx(0.0999)
    assert p.spot_usdt == pytest.approx(4_000.0)
    assert p.cum_fees_spot == pytest.approx(6.0)


def test_perp_open_partial_close_and_flip():
    p = Portfolio(initial_usdt=0, spot_usdt=0, fut_wallet=10_000)
    p.apply_fill(fill(Market.PERP, Side.SELL, 0.1, 60_000))
    p.apply_fill(fill(Market.PERP, Side.SELL, 0.1, 62_000))
    assert p.perp_qty == pytest.approx(-0.2) and p.perp_entry == pytest.approx(61_000)
    p.apply_fill(fill(Market.PERP, Side.BUY, 0.05, 59_000))  # close part at a profit
    assert p.fut_wallet == pytest.approx(10_000 + 0.05 * 2_000)
    assert p.perp_qty == pytest.approx(-0.15) and p.perp_entry == pytest.approx(61_000)
    p.apply_fill(fill(Market.PERP, Side.BUY, 0.25, 60_000))  # close and flip long 0.1
    assert p.perp_qty == pytest.approx(0.1) and p.perp_entry == pytest.approx(60_000)
    assert p.fut_wallet == pytest.approx(10_000 + 100 + 0.15 * 1_000)


def test_cannot_oversell_spot():
    p = Portfolio(initial_usdt=0, spot_usdt=0, spot_btc=0.01)
    with pytest.raises(ValueError):
        p.apply_fill(fill(Market.SPOT, Side.SELL, 0.02, 60_000))


def test_pnl_identity_through_full_lifecycle():
    """equity - initial == funding - costs + price_pnl, and price_pnl == basis + delta."""
    p = Portfolio(initial_usdt=12_000, spot_usdt=6_100, fut_wallet=5_900)
    p.mark_delta(60_000)
    # entry: spot bought above its decision mid (latency + spread), perp sold below
    p.apply_fill(fill(Market.SPOT, Side.BUY, 0.1001, 60_010, fee_usdt=6.0, fee_asset="BTC", fee_amount=0.0001001, decision_mid=60_000, fill_mid=60_005))
    p.apply_fill(fill(Market.PERP, Side.SELL, 0.1, 60_020, fee_usdt=3.0, decision_mid=60_030, fill_mid=60_025))
    p.add_leg_risk(0.5)
    p.mark_delta(60_005)
    for mid, mark in ((61_000, 61_040), (59_500, 59_520), (62_000, 62_070)):
        p.mark_delta(mid)
        v = p.value(mid, mark)
        assert v.total_pnl_usdt == pytest.approx(v.funding_usdt - v.costs_usdt + v.price_pnl_usdt)
        assert v.price_pnl_usdt == pytest.approx(v.basis_pnl_usdt + v.delta_pnl_usdt)
    p.apply_funding(funding_payment(p.perp_qty, 62_070, 0.0001))
    # exit
    p.apply_fill(fill(Market.PERP, Side.BUY, 0.1, 62_080, fee_usdt=3.1, decision_mid=62_070, fill_mid=62_075))
    p.apply_fill(fill(Market.SPOT, Side.SELL, p.spot_btc, 61_990, fee_usdt=6.2, decision_mid=62_000, fill_mid=61_995))
    v = p.value(62_000, 62_070)
    assert not p.in_position
    assert v.total_pnl_usdt == pytest.approx(v.funding_usdt - v.costs_usdt + v.price_pnl_usdt)
    assert v.costs_usdt == pytest.approx(p.cum_fees_spot + p.cum_fees_perp + p.cum_spread_impact + p.cum_latency)
    assert v.funding_usdt > 0


def test_transfers_and_liquidation_floor():
    p = Portfolio(initial_usdt=1_000, spot_usdt=1_000, fut_wallet=100)
    assert p.transfer_spot_to_futures(300, fee=1.0) == pytest.approx(299)
    assert p.fut_wallet == pytest.approx(399) and p.cum_transfer_fees == 1.0
    p.apply_fill(fill(Market.PERP, Side.SELL, 0.01, 60_000))
    liq_fee = 0.01 * 100_000 * 0.0125
    absorbed = p.apply_liquidation_fill(fill(Market.PERP, Side.BUY, 0.01, 100_000, fee_usdt=liq_fee))
    assert p.cum_liquidation_fees == pytest.approx(liq_fee) and p.cum_fees_perp == 0.0
    assert p.fut_wallet == 0.0 and p.perp_qty == 0.0
    assert absorbed == pytest.approx(400 + liq_fee - 399)


def test_portfolio_round_trips_through_dict():
    p = Portfolio(initial_usdt=1, spot_usdt=2, spot_btc=0.3, fut_wallet=4, perp_qty=-0.3, perp_entry=60_000, cum_funding=1.5)
    assert Portfolio.from_dict(p.to_dict()) == p


def test_aud_view_decomposition():
    v = aud_view(equity_usdt=13_000, initial_usdt=12_000, start_capital_aud=20_000, start_fx_mid=1.6, fx_mid=1.5, unwound_aud=19_300, risk_free_aud=300)
    assert v.strategy_pnl_aud == pytest.approx(1_500)
    assert v.fx_translation_aud == pytest.approx(-1_200)
    assert v.onramp_cost_aud == pytest.approx(800)
    assert v.net_pnl_aud_mtm == pytest.approx(v.strategy_pnl_aud + v.fx_translation_aud - v.onramp_cost_aud)
    assert v.excess_vs_cash_aud == pytest.approx(-700 - 300)


def test_risk_free_accrual():
    assert risk_free_accrual(20_000, 4.85, 365) == pytest.approx(20_000 * ((1 + 0.0485 / 365) ** 365 - 1))
    assert risk_free_accrual(20_000, 4.85, 0) == 0.0
