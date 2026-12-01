"""Fee calculation, BTC-denominated spot buy fees, gross-up and sizing."""

from __future__ import annotations

import pytest

from carrybot.costs.fees import compute_fee
from carrybot.costs.model import round_down, round_up, spot_buy_qty_for, spot_net_received, target_perp_qty
from carrybot.models import InstrumentRules, Market, Side
from tests.conftest import override

RULES = InstrumentRules(0.00001, 5.0, 0.001, 100.0, 8 * 3600 * 1000, "test")


def test_default_taker_rates(cfg):
    assert cfg.fees.spot_fee_rate == pytest.approx(0.001)
    assert cfg.fees.perp_fee_rate == pytest.approx(0.0005)


def test_spot_buy_fee_charged_in_btc(cfg):
    f = compute_fee(cfg.fees, Market.SPOT, Side.BUY, 0.1, 60_000.0)
    assert f.asset == "BTC"
    assert f.amount == pytest.approx(0.0001)
    assert f.usdt == pytest.approx(6.0)


def test_spot_sell_fee_in_usdt(cfg):
    f = compute_fee(cfg.fees, Market.SPOT, Side.SELL, 0.1, 60_000.0)
    assert f.asset == "USDT" and f.amount == pytest.approx(6.0)


def test_perp_fee_on_notional(cfg):
    for side in (Side.BUY, Side.SELL):
        f = compute_fee(cfg.fees, Market.PERP, side, 0.1, 60_000.0)
        assert f.asset == "USDT" and f.usdt == pytest.approx(3.0)


def test_maker_what_if_uses_maker_rates(cfg):
    m = override(cfg, fees={"fill_liquidity": "maker"})
    assert compute_fee(m.fees, Market.PERP, Side.SELL, 1.0, 100.0).usdt == pytest.approx(0.02)


def test_fee_in_quote_when_bnb_style(cfg):
    c = override(cfg, fees={"spot_buy_fee_in_base_asset": False})
    f = compute_fee(c.fees, Market.SPOT, Side.BUY, 0.1, 60_000.0)
    assert f.asset == "USDT" and f.usdt == pytest.approx(6.0)


def test_gross_up_keeps_hedge_matched(cfg):
    gross = spot_buy_qty_for(0.1, cfg.fees, 0.00001)
    net = spot_net_received(gross, cfg.fees)
    assert net >= 0.1
    assert net - 0.1 < 0.00001  # overshoot below one step


def test_rounding_helpers():
    assert round_down(0.12345, 0.001) == 0.123
    assert round_up(0.12301, 0.001) == 0.124
    assert round_down(0.3, 0.1) == 0.3  # float-safe
    assert round_up(0.3, 0.1) == 0.3


def test_sizing_respects_leverage_reserve_and_step(cfg):
    q1 = target_perp_qty(13_000.0, 60_000.0, cfg.position, cfg.fees, RULES)
    # 13000 * 0.9 / (1 + 1 + 0.0015) ≈ 5845.6 USDT -> 0.0974 BTC -> step 0.001
    assert q1 == 0.097
    two_x = override(cfg, position={"leverage": 2.0})
    q2 = target_perp_qty(13_000.0, 60_000.0, two_x.position, two_x.fees, RULES)
    assert q2 > q1  # less collateral per unit at 2x
    capped = override(cfg, position={"max_notional_usdt": 1_000.0})
    assert target_perp_qty(13_000.0, 60_000.0, capped.position, capped.fees, RULES) == 0.016


def test_sizing_below_min_notional_returns_zero(cfg):
    assert target_perp_qty(150.0, 60_000.0, cfg.position, cfg.fees, RULES) == 0.0
