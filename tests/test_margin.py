"""Liquidation price, maintenance margin tiers, margin ratio, top-up / deleverage sizing."""

from __future__ import annotations

import math

import pytest

from carrybot.config import MaintenanceTier
from carrybot.sim.margin import (
    build_tiers,
    deleverage_qty,
    liquidation_price,
    maintenance_margin,
    margin_state,
    needs_topup,
    required_topup,
    tier_for,
)
from tests.conftest import override


@pytest.fixture
def tiers(cfg):
    return build_tiers(cfg.margin.maintenance_tiers)


def test_maintenance_amounts_make_mm_continuous(tiers):
    # derived cum for tier 2 = 300k * (0.5% - 0.4%) = 300
    assert tiers[1].cum == pytest.approx(300.0)
    assert tiers[2].cum == pytest.approx(300.0 + 800_000 * 0.0015)
    for t in tiers[1:]:
        below = tier_for(t.floor - 1e-6, tiers)
        assert t.floor * below.mmr - below.cum == pytest.approx(t.floor * t.mmr - t.cum)


def test_binance_documented_long_example():
    """Binance's published USDⓈ-M example: WB=1,535,443.01, cum=135,365, long 3,683.979 @ 1,456.84,
    MMR 10% -> liquidation price 1,114.78."""
    tiers = build_tiers([MaintenanceTier(floor_usdt=0, mmr_pct=10.0)])
    tiers = [type(tiers[0])(floor=0, mmr=0.10, cum=135_365.0)]
    lp = liquidation_price(1_535_443.01, 3_683.979, 1_456.84, tiers)
    assert lp == pytest.approx(1_114.78, abs=0.01)


def test_short_1x_liquidates_near_double(tiers):
    q, entry = 0.1, 60_000.0
    wallet = q * entry  # 1x
    lp = liquidation_price(wallet, -q, entry, tiers)
    assert lp == pytest.approx(2 * entry / 1.004, rel=1e-9)


def test_short_2x(tiers):
    q, entry = 0.1, 60_000.0
    lp = liquidation_price(q * entry / 2, -q, entry, tiers)
    assert lp == pytest.approx(1.5 * entry / 1.004, rel=1e-9)


@pytest.mark.parametrize("qty,entry,wallet", [(-0.1, 60_000, 6_000), (-0.1, 60_000, 3_000), (-50.0, 60_000, 1_600_000), (0.2, 60_000, 6_000)])
def test_property_balance_equals_maintenance_at_lp(cfg, tiers, qty, entry, wallet):
    lp = liquidation_price(wallet, qty, entry, tiers)
    st = margin_state(wallet, qty, entry, lp, 0.0, cfg.margin, tiers)
    assert st.margin_balance == pytest.approx(st.maintenance, rel=1e-9, abs=1e-6)
    assert st.margin_ratio == pytest.approx(1.0, rel=1e-9)


def test_tier_switch_is_consistent(cfg, tiers):
    # 50 BTC short at 60k: 3M notional at entry, notional at LP sits in a higher tier
    lp = liquidation_price(1_600_000, -50.0, 60_000, tiers)
    assert tier_for(50 * lp, tiers) is not tiers[0]


def test_spot_collateral_pushes_out_or_removes_liquidation(cfg, tiers):
    m = override(cfg, margin={"spot_as_collateral": True}).margin
    plain = margin_state(1_000.0, -0.1, 60_000, 60_000, 0.1, cfg.margin, tiers)
    st = margin_state(1_000.0, -0.1, 60_000, 60_000, 0.1, m, tiers)
    assert st.collateral_usdt == pytest.approx(0.1 * 0.95 * 60_000)
    # 95% collateral hedges 95% of the short's loss: liquidation moves far out but still exists
    assert st.liquidation_price > 10 * plain.liquidation_price
    # collateral worth more than the short (incl. maintenance) can never be liquidated by price
    assert margin_state(1_000.0, -0.1, 60_000, 60_000, 0.2, m, tiers).liquidation_price is None


def test_margin_ratio_and_distance(cfg, tiers):
    st = margin_state(6_000.0, -0.1, 60_000, 60_000, 0.1, cfg.margin, tiers)
    assert st.maintenance == pytest.approx(0.1 * 60_000 * 0.004)
    assert st.margin_ratio == pytest.approx(24.0 / 6_000.0)
    assert st.liq_distance_pct == pytest.approx((2 / 1.004 - 1) * 100)
    assert not needs_topup(st, cfg.margin)


def test_margin_ratio_infinite_when_balance_gone(cfg, tiers):
    st = margin_state(100.0, -0.1, 60_000, 62_000, 0.0, cfg.margin, tiers)
    assert math.isinf(st.margin_ratio)


def test_topup_restores_targets(cfg, tiers):
    q, entry = 0.1, 60_000.0
    wallet = q * entry
    mark = 105_000.0  # BTC +75%: distance to liquidation now < 20%
    st = margin_state(wallet, -q, entry, mark, q, cfg.margin, tiers)
    assert needs_topup(st, cfg.margin)
    x = required_topup(st, -q, entry, mark, q, cfg.margin, tiers)
    after = margin_state(wallet + x, -q, entry, mark, q, cfg.margin, tiers)
    assert not needs_topup(after, cfg.margin)
    assert after.liq_distance_pct == pytest.approx(cfg.margin.topup_target_liquidation_distance_pct, abs=1e-3)
    assert after.liq_distance_pct > cfg.margin.min_liquidation_distance_pct  # hysteresis: no immediate re-trigger


def test_deleverage_restores_targets(cfg, tiers):
    q, entry, mark = 0.1, 60_000.0, 105_000.0
    d = deleverage_qty(6_000.0, -q, entry, mark, mark, q, 0.0, 0.0015, cfg.margin, tiers, 0.001)
    assert 0 < d <= q
    realised = d * (entry - mark)
    new_wallet = 6_000.0 + realised + d * mark - d * 2 * mark * 0.0015
    st = margin_state(new_wallet, -(q - d), entry, mark, q - d, cfg.margin, tiers)
    assert not needs_topup(st, cfg.margin)


def test_maintenance_zero_without_position(tiers):
    assert maintenance_margin(0.0, tiers) == 0.0
    assert liquidation_price(1000.0, 0.0, 60_000, tiers) is None


def test_deleverage_restores_the_topup_target_not_just_the_trigger(cfg, tiers):
    """Same hysteresis as a top-up: after a deleverage the liquidation distance is back at
    the restore target, so the next small move does not trigger another (drip) deleverage."""
    q, entry, mark = 0.1, 60_000.0, 105_000.0
    d = deleverage_qty(6_000.0, -q, entry, mark, mark, q, 0.0, 0.0015, cfg.margin, tiers, 0.001)
    realised = d * (entry - mark)
    new_wallet = 6_000.0 + realised + d * mark - d * 2 * mark * 0.0015
    st = margin_state(new_wallet, -(q - d), entry, mark, q - d, cfg.margin, tiers)
    assert st.liq_distance_pct >= cfg.margin.topup_target_liquidation_distance_pct - 1e-6
    # one quantity step less would not have reached the target
    d1 = d - 0.001
    w1 = 6_000.0 + d1 * (entry - mark) + d1 * mark - d1 * 2 * mark * 0.0015
    assert margin_state(w1, -(q - d1), entry, mark, q - d1, cfg.margin, tiers).liq_distance_pct < cfg.margin.topup_target_liquidation_distance_pct


def test_no_deleverage_inside_the_hysteresis_band(cfg, tiers):
    q, entry = 0.1, 60_000.0
    # liquidation distance between the trigger (20 %) and the restore target (35 %): leave it alone
    for mark in (70_000.0, 75_000.0):
        st = margin_state(6_000.0, -q, entry, mark, q, cfg.margin, tiers)
        assert cfg.margin.min_liquidation_distance_pct < st.liq_distance_pct
        assert deleverage_qty(6_000.0, -q, entry, mark, mark, q, 0.0, 0.0015, cfg.margin, tiers, 0.001) == 0.0


def test_deleverage_respects_the_exchange_minimum_order(cfg, tiers):
    q, entry, mark = 0.1, 60_000.0, 105_000.0
    d = deleverage_qty(6_000.0, -q, entry, mark, mark, q, 0.0, 0.0015, cfg.margin, tiers, 0.001)
    big_min = d + 0.02
    assert deleverage_qty(6_000.0, -q, entry, mark, mark, q, 0.0, 0.0015, cfg.margin, tiers, 0.001, min_qty=big_min) == pytest.approx(round(big_min, 3), abs=1e-9)
    assert deleverage_qty(6_000.0, -q, entry, mark, mark, q, 0.0, 0.0015, cfg.margin, tiers, 0.001, min_qty=5.0) == q  # never more than the position
