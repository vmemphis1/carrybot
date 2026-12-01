"""Reliability metrics and the predicted-vs-realised tracker."""

from __future__ import annotations

import math

import pytest

from carrybot.models import TradeResult
from carrybot.reliability.metrics import calibration, histogram, reliability_report, summarise
from carrybot.reliability.tracker import ReliabilityTracker
from carrybot.storage.db import Database
from carrybot.strategy.carry import Action, DecisionInputs, decide
from tests.test_ledger_funding import fill
from carrybot.models import Market, Side

H8 = 8 * 3600 * 1000


def test_summarise_hit_rate_and_errors():
    pred = [1.0, 2.0, -1.0, 0.5]
    real = [1.5, -1.0, -2.0, 0.5]
    s = summarise(pred, real)
    assert s.n == 4
    assert s.hit_rate == pytest.approx(3 / 4)  # one sign miss
    errs = [0.5, -3.0, -1.0, 0.0]
    assert s.mean_error == pytest.approx(sum(errs) / 4)
    assert s.mae == pytest.approx(sum(abs(e) for e in errs) / 4)
    assert s.rmse == pytest.approx(math.sqrt(sum(e * e for e in errs) / 4))
    assert s.percentiles["p50"] == pytest.approx(-0.5)
    assert s.share_real_ge_pred == pytest.approx(2 / 4)


def test_summarise_skips_missing_and_handles_empty():
    assert summarise([None, 1.0], [2.0, None]).n == 0
    assert math.isnan(summarise([], []).hit_rate)


def test_calibration_buckets():
    pred = [-2, -0.5, 0.2, 0.7, 0.8, 3]
    real = [-1, 0.5, 0.1, 0.9, 0.5, 2]
    rows = calibration(pred, real, edges=[0, 1])
    assert [r["n"] for r in rows] == [2, 3, 1]
    mid = rows[1]
    assert mid["mean_pred"] == pytest.approx((0.2 + 0.7 + 0.8) / 3)
    assert mid["mean_real"] == pytest.approx((0.1 + 0.9 + 0.5) / 3)
    assert rows[0]["hit_rate"] == pytest.approx(0.5)


def test_histogram_counts():
    h = histogram([0, 1, 2, 3, 4, 5, 6, 7, 8, 9], bins=5)
    assert sum(b["count"] for b in h) == 10 and len(h) == 5


def _decision(cfg, predicted, trailing, in_position=False, notional=10_000.0):
    inp = DecisionInputs(0, H8, predicted, [trailing] * 21, in_position, 5, None, 0, notional, 30.0, 15.0)
    return inp, decide(inp, cfg.strategy)


def test_tracker_hypothetical_interval_and_horizon(cfg):
    db = Database(":memory:")
    tr = ReliabilityTracker(db, cfg)
    t = 100 * H8
    inp, d = _decision(cfg, 0.0001, 0.0001)
    inp = DecisionInputs(t, H8, *list(inp.__dict__.values())[2:])
    assert d.action is Action.STAY_FLAT
    tr.record_decision(decision_id="d1", decision=d, inputs=inp, decision_ts_ms=t - 300_000, in_position_after=False,
                       notional_usdt=10_000.0, planned_trade_cost_usdt=0.0)
    row = db.query("SELECT * FROM interval_predictions")[0]
    assert row["hypothetical"] == 1
    assert row["pred_funding_usdt"] == pytest.approx(0.00007 * 10_000)
    # settlement at T and the following intervals
    for k in range(d.n_hold):
        tr.on_settled_rate(t + k * H8, 0.0001, None, H8)
    tr.finalize_intervals(t + H8)
    row = db.query("SELECT * FROM interval_predictions")[0]
    assert row["status"] == "realised"
    assert row["realised_funding_usdt"] == pytest.approx(1.0)  # hypothetical short on 10k at 0.01%
    assert row["next_realised_rate"] == pytest.approx(0.0001)
    hz = db.query("SELECT * FROM horizon_predictions")[0]
    assert hz["status"] == "realised" and hz["intervals_realised"] == d.n_hold
    assert hz["realised_net_usdt"] == pytest.approx(0.0001 * 10_000 * d.n_hold - 30.0)
    assert hz["pred_net_usdt"] == pytest.approx(0.00007 * 10_000 * d.n_hold - 30.0)


def test_tracker_real_interval_counts_unplanned_costs(cfg):
    db = Database(":memory:")
    tr = ReliabilityTracker(db, cfg)
    t = 200 * H8
    inp, d = _decision(cfg, 0.0001, 0.0002, in_position=True)
    inp = DecisionInputs(t, H8, *list(inp.__dict__.values())[2:])
    assert d.action is Action.HOLD
    tr.record_decision(decision_id="d2", decision=d, inputs=inp, decision_ts_ms=t - 300_000, in_position_after=True,
                       notional_usdt=10_000.0, planned_trade_cost_usdt=0.0)
    # an unplanned rebalance inside the interval costs 2 USDT
    trade = TradeResult("r1", "rebalance", "drift", t - 100_000, t, [fill(Market.PERP, Side.SELL, 0.01, 60_000, fee_usdt=2.0, ts=t - 100_000)])
    db.add_trade(trade, None, None)
    tr.on_settled_rate(t, 0.0001, actual_funding_usdt=1.02, interval_ms=H8)
    tr.finalize_intervals(t + H8)
    row = db.query("SELECT * FROM interval_predictions")[0]
    assert row["hypothetical"] == 0
    assert row["pred_net_usdt"] == pytest.approx(0.0001 * 0.7 * 10_000)
    assert row["realised_costs_usdt"] == pytest.approx(2.0)
    assert row["realised_net_usdt"] == pytest.approx(1.02 - 2.0)


def test_report_builds_on_empty_db(cfg):
    rep = reliability_report(Database(":memory:"), cfg.reliability)
    assert rep["counts"]["intervals"] == 0
    assert rep["costs"]["trades"] == 0
