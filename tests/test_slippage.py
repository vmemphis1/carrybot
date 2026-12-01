"""Order-book walking and slippage."""

from __future__ import annotations

import pytest

from carrybot.costs.slippage import slippage_cost, synthetic_snapshot, walk_book, walk_levels
from carrybot.models import BookSnapshot, Market, Side


def book(bids, asks):
    return BookSnapshot("binance", Market.SPOT, "BTCUSDT", 1, None, 0, 0, tuple(bids), tuple(asks))


ASKS = [(100.0, 1.0), (101.0, 2.0), (103.0, 5.0)]
BIDS = [(99.0, 1.5), (98.0, 1.0), (95.0, 10.0)]


def test_buy_walks_asks_vwap_across_levels():
    r = walk_levels(ASKS, 2.5, Side.BUY, thin_penalty_bps=25)
    # 1.0 @100 + 1.5 @101 = 251.5 / 2.5
    assert r.vwap == pytest.approx(251.5 / 2.5)
    assert r.levels_used == 2 and not r.thin and r.worst_price == 101.0


def test_sell_walks_bids():
    r = walk_levels(BIDS, 2.0, Side.SELL, thin_penalty_bps=25)
    assert r.vwap == pytest.approx((1.5 * 99 + 0.5 * 98) / 2.0)


def test_exact_level_consumption():
    r = walk_levels(ASKS, 1.0, Side.BUY, 0)
    assert r.vwap == 100.0 and r.levels_used == 1


def test_thin_book_remainder_gets_penalty():
    r = walk_levels(ASKS, 10.0, Side.BUY, thin_penalty_bps=100)  # visible depth 8
    penalty_px = 103.0 * 1.01
    expected = (1 * 100 + 2 * 101 + 5 * 103 + 2 * penalty_px) / 10
    assert r.thin and r.unfilled_qty == pytest.approx(2.0)
    assert r.vwap == pytest.approx(expected)
    s = walk_levels(BIDS, 13.0, Side.SELL, thin_penalty_bps=100)
    assert s.worst_price == pytest.approx(95.0 * 0.99)  # sells are penalised downwards


def test_slippage_vs_mid_sign_convention():
    snap = book(BIDS, ASKS)
    assert snap.mid == pytest.approx(99.5)
    buy = walk_book(snap, Side.BUY, 2.5, 0)
    sell = walk_book(snap, Side.SELL, 2.0, 0)
    assert slippage_cost(Side.BUY, buy.vwap, snap.mid, 2.5) > 0
    assert slippage_cost(Side.SELL, sell.vwap, snap.mid, 2.0) > 0
    assert slippage_cost(Side.BUY, 99.0, 99.5, 1.0) == pytest.approx(-0.5)  # price improvement


def test_slippage_grows_with_size():
    snap = book(BIDS, ASKS)
    costs = [slippage_cost(Side.BUY, walk_book(snap, Side.BUY, q, 25).vwap, snap.mid, q) / q for q in (0.5, 2.0, 6.0)]
    assert costs == sorted(costs)


def test_synthetic_book_charges_exact_bps():
    s = synthetic_snapshot("binance", Market.PERP, "BTCUSDT", 60_000.0, 0.5, 2.0, 0)
    assert s.mid == pytest.approx(60_000.0)
    r = walk_book(s, Side.BUY, 1234.5, 0)  # unlimited depth: never thin
    assert not r.thin
    assert r.vwap == pytest.approx(60_000.0 * (1 + 2.5e-4))
    assert slippage_cost(Side.BUY, r.vwap, s.mid, 1.0) == pytest.approx(60_000.0 * 2.5e-4)


def test_empty_side_raises():
    with pytest.raises(ValueError):
        walk_levels([], 1.0, Side.BUY, 0)
