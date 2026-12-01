"""AUD <-> USDT programme conversion costs."""

from __future__ import annotations

import pytest

from carrybot.costs.fx import aud_to_usdt, usdt_to_aud
from carrybot.fx.providers import BtcMarkets, IndependentReserve, Kraken, combine_quotes
from carrybot.models import FxQuote
from tests.conftest import override

Q = FxQuote("test", bid=1.4990, ask=1.5010, ts_ms=0)


def test_aud_to_usdt_pays_ask_fee_and_transfer(cfg):
    c = aud_to_usdt(20_000.0, Q, cfg.fx)
    expected = 20_000.0 / 1.5010 * (1 - 0.002) - 1.0
    assert c.amount_out == pytest.approx(expected)
    assert c.cost_aud == pytest.approx(20_000.0 - expected * 1.5)
    assert c.cost_aud > 0


def test_usdt_to_aud_pays_bid_fee_and_transfer(cfg):
    c = usdt_to_aud(10_000.0, Q, cfg.fx)
    expected = (10_000.0 - 1.0) * 1.4990 * (1 - 0.002)
    assert c.amount_out == pytest.approx(expected)
    assert c.cost_aud == pytest.approx(10_000.0 * 1.5 - expected)


def test_round_trip_costs_roughly_two_fees_plus_spread(cfg):
    usdt = aud_to_usdt(20_000.0, Q, cfg.fx).amount_out
    aud_back = usdt_to_aud(usdt, Q, cfg.fx).amount_out
    loss_pct = (1 - aud_back / 20_000.0) * 100
    # 2 x 0.20% fee + full spread (~0.133%) + 2 USDT transfers (~0.015%)
    assert loss_pct == pytest.approx(0.4 + 0.1333 + 0.015, abs=0.01)


def test_extra_spread_increases_cost(cfg):
    worse = override(cfg, fx={"extra_spread_pct": 0.5})
    assert aud_to_usdt(1000, Q, worse.fx).amount_out < aud_to_usdt(1000, Q, cfg.fx).amount_out


def test_tiny_amount_rejected(cfg):
    with pytest.raises(ValueError):
        aud_to_usdt(1.0, Q, cfg.fx)


def test_provider_parsers_on_documented_payloads():
    assert BtcMarkets.parse({"marketId": "USDT-AUD", "bestBid": "1.5001", "bestAsk": "1.5027"}) == (1.5001, 1.5027)
    assert IndependentReserve.parse({"CurrentHighestBidPrice": 1.49953, "CurrentLowestOfferPrice": 1.50049}) == (1.49953, 1.50049)
    k = {"error": [], "result": {"USDTAUD": {"a": ["1.499700", "44", "44.000"], "b": ["1.499500", "834", "834.000"]}}}
    assert Kraken.parse(k) == (1.4995, 1.4997)


def test_combine_requires_min_providers():
    q = FxQuote("a", 1.49, 1.51, 0, ("a",))
    combined, _ = combine_quotes([q], max_divergence_pct=1.0, min_providers=2, now_ms=0)
    assert combined is None
