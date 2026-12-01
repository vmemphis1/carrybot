"""Simulated execution: latency-delayed fills, leg risk, predicted vs realised costs."""

from __future__ import annotations

import asyncio

import pytest

from carrybot.models import BookSnapshot, Market, OrderIntent, Side
from carrybot.sim.execution import PaperExecutor
from tests.conftest import override


class FakeTime:
    def __init__(self, t0=1_000_000):
        self.t = t0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += int(round(seconds * 1000))


class TimedBooks:
    """Book mid moves linearly with time so fill-time vs decision-time is observable."""

    def __init__(self, clock, spot_drift_per_ms=0.0, perp_drift_per_ms=0.0, depth=10.0, age_ms=100):
        self.clock = clock
        self.t0 = clock.t
        self.drift = {Market.SPOT: spot_drift_per_ms, Market.PERP: perp_drift_per_ms}
        self.depth = depth
        self.age_ms = age_ms

    def snapshot(self, market):
        mid = 60_000.0 + self.drift[market] * (self.clock.t - self.t0) + (10.0 if market is Market.PERP else 0.0)
        bids = ((mid - 0.5, self.depth), (mid - 5.0, self.depth))
        asks = ((mid + 0.5, self.depth), (mid + 5.0, self.depth))
        return BookSnapshot("binance", market, "BTCUSDT", self.clock.t, None, self.clock.t, self.clock.t, bids, asks)

    def book_age_ms(self, market):
        return self.age_ms


def ids():
    n = iter(range(10_000))
    return lambda: f"id{next(n)}"


def entry_intents():
    return [OrderIntent(Market.SPOT, Side.BUY, 0.1), OrderIntent(Market.PERP, Side.SELL, 0.1)]


def run_exec(cfg, books, clock, intents=None, first=Market.SPOT):
    ex = PaperExecutor(books, clock.now, cfg, sleep=clock.sleep, id_factory=ids())
    return asyncio.run(ex.execute(intents or entry_intents(), kind="entry", reason="test", interval_funding_time_ms=0, first_market=first))


def test_fills_use_post_latency_book_not_decision_book(cfg):
    clock = FakeTime()
    books = TimedBooks(clock, spot_drift_per_ms=0.1)  # spot rises 0.1 USDT per ms
    res = run_exec(cfg, books, clock)
    spot = res.legs[0]
    assert spot.market is Market.SPOT and spot.leg_index == 0
    assert spot.fill_ts_ms - spot.decision_ts_ms == cfg.execution.latency_ms
    assert spot.fill_mid == pytest.approx(spot.decision_mid + 0.1 * cfg.execution.latency_ms)
    assert spot.vwap == pytest.approx(spot.fill_mid + 0.5)
    assert spot.predicted_vwap == pytest.approx(spot.decision_mid + 0.5)
    # latency cost is the adverse drift; spread cost is the half spread
    assert spot.latency_usdt == pytest.approx(0.1 * 250 * 0.1)
    assert spot.spread_impact_usdt == pytest.approx(0.5 * 0.1)
    assert spot.predicted_slippage_usdt == pytest.approx(0.5 * 0.1)


def test_sequential_second_leg_timing_and_leg_risk(cfg):
    clock = FakeTime()
    books = TimedBooks(clock, perp_drift_per_ms=-0.2)  # perp falls while we wait to sell it
    res = run_exec(cfg, books, clock)
    perp = res.legs[1]
    ex = cfg.execution
    assert perp.fill_ts_ms - perp.decision_ts_ms == ex.latency_ms + ex.leg_gap_ms + ex.latency_ms
    gap_ms = ex.leg_gap_ms + ex.latency_ms
    # selling into a falling market between the two fills costs qty * drop
    assert res.leg_risk_usdt == pytest.approx(0.1 * 0.2 * gap_ms)
    assert res.leg_risk_usdt > 0


def test_concurrent_mode_shorter_gap(cfg):
    conc = override(cfg, execution={"leg_mode": "concurrent"})
    clock = FakeTime()
    res = run_exec(conc, TimedBooks(clock, perp_drift_per_ms=-0.2), clock)
    perp = res.legs[1]
    assert perp.fill_ts_ms - perp.decision_ts_ms == conc.execution.latency_ms + conc.execution.leg_gap_ms
    assert res.leg_risk_usdt == pytest.approx(0.1 * 0.2 * conc.execution.leg_gap_ms)


def test_first_leg_ordering(cfg):
    clock = FakeTime()
    res = run_exec(cfg, TimedBooks(clock), clock, first=Market.PERP)
    assert [lg.market for lg in res.legs] == [Market.PERP, Market.SPOT]


def test_fees_and_totals(cfg):
    clock = FakeTime()
    res = run_exec(cfg, TimedBooks(clock), clock)
    spot, perp = res.legs
    assert spot.fee_asset == "BTC" and spot.fee_amount == pytest.approx(0.1 * 0.001)
    assert perp.fee_usdt == pytest.approx(0.1 * perp.vwap * 0.0005)
    assert res.total_cost_usdt == pytest.approx(res.fees_usdt + res.slippage_usdt)
    assert res.predicted_cost_usdt == pytest.approx(sum(lg.predicted_fee_usdt + lg.predicted_slippage_usdt for lg in res.legs))
    assert len(res.snapshots) == 4  # two decision books + two fill books


def test_thin_book_flagged(cfg):
    clock = FakeTime()
    res = run_exec(cfg, TimedBooks(clock, depth=0.02), clock)
    assert all(lg.thin_book for lg in res.legs)


def test_stale_book_flagged(cfg):
    clock = FakeTime()
    res = run_exec(cfg, TimedBooks(clock, age_ms=int(cfg.feeds.max_staleness_s * 1000) + 1), clock)
    assert all(lg.stale_book for lg in res.legs)
