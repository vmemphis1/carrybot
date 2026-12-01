"""Hedge rebalancing only beyond the threshold."""

from __future__ import annotations

import pytest

from carrybot.models import InstrumentRules, Market, Side
from carrybot.strategy.rebalance import rebalance_intent
from tests.conftest import override

RULES = InstrumentRules(0.00001, 5.0, 0.001, 100.0, 8 * 3600 * 1000, "test")
PX = 60_000.0
NOTIONAL = 12_000.0  # 0.2 BTC


def test_within_threshold_no_trade(cfg):
    intent, why = rebalance_intent(0.003, NOTIONAL, PX, cfg.rebalance, cfg.fees, RULES, 0.2)  # 1.5%
    assert intent is None and "within" in why


def test_too_long_sells_more_perp(cfg):
    intent, _ = rebalance_intent(0.005, NOTIONAL, PX, cfg.rebalance, cfg.fees, RULES, 0.205)  # 2.5%
    assert intent.market is Market.PERP and intent.side is Side.SELL and intent.qty == pytest.approx(0.005)


def test_too_short_buys_back_perp(cfg):
    intent, _ = rebalance_intent(-0.006, NOTIONAL, PX, cfg.rebalance, cfg.fees, RULES, 0.194)
    assert intent.side is Side.BUY and intent.qty == pytest.approx(0.006)


def test_spot_leg_variant(cfg):
    c = override(cfg, rebalance={"leg": "spot"})
    sell, _ = rebalance_intent(0.005, NOTIONAL, PX, c.rebalance, c.fees, RULES, 0.205)
    assert sell.market is Market.SPOT and sell.side is Side.SELL and sell.qty == pytest.approx(0.005)
    buy, _ = rebalance_intent(-0.005, NOTIONAL, PX, c.rebalance, c.fees, RULES, 0.195)
    assert buy.side is Side.BUY and buy.qty > 0.005  # grossed up for the BTC fee


def test_below_min_order_is_skipped(cfg):
    small = 1_000.0  # tiny position: 2.5% drift is only 25 USDT, under the perp minimum
    intent, why = rebalance_intent(0.0004166, small, PX, cfg.rebalance, cfg.fees, RULES, 0.017)
    assert intent is None and "minimum" in why
