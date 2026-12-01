"""Prediction-reliability bookkeeping: PREDICTED net carry next to REALISED net carry.

Three levels are recorded (all in the same SQLite schema, live or backtest):

1. Interval level (one row per funding timestamp T, written at the decision
   for T): predicted funding (conservative forecast x notional) minus the
   predicted cost of the trade decided at that moment, vs the realised funding
   at T (actual if a position was held, otherwise hypothetical on the
   reference notional) minus the realised cost of every trade attributed to T
   (including unplanned rebalances/top-ups, which count as prediction error).
   Also keeps the live "nowcast" rate and the NEXT interval's settled rate to
   measure nowcast and one-step-ahead forecast accuracy separately.

2. Horizon level (one row per decision): predicted net carry of holding a
   position for the full holding period (forecast x n_hold x notional - round
   trip cost) vs the funding actually paid over those n_hold settlements minus
   the same cost estimate (cost accuracy is measured separately at fill level).

3. Round-trip level (one row per actual trade entry->exit): predicted vs
   realised net carry, all costs and basis P&L included.
"""

from __future__ import annotations

import json
from typing import Any

from carrybot.config import Config
from carrybot.storage.db import Database
from carrybot.strategy.carry import Action, Decision, DecisionInputs


class ReliabilityTracker:
    def __init__(self, db: Database, cfg: Config):
        self.db = db
        self.cfg = cfg

    # ---- at decision time --------------------------------------------------------------
    def record_decision(
        self,
        *,
        decision_id: str,
        decision: Decision,
        inputs: DecisionInputs,
        decision_ts_ms: int,
        in_position_after: bool,
        notional_usdt: float,
        planned_trade_cost_usdt: float,
        funding_at_t: bool = True,
    ) -> None:
        forecast = decision.rates.conservative
        if forecast is None or notional_usdt <= 0:
            return  # no forecast possible (insufficient history / no size): nothing to score
        # Flat (and not trading): a hypothetical position on the reference notional.
        # Exiting before T: a real (zero-funding) interval that only carries exit costs.
        exiting_now = decision.action is Action.EXIT and not decision.defer_exit
        late_entry = decision.action is Action.ENTER and not funding_at_t  # funds still in transit at T
        hypothetical = not in_position_after and not exiting_now and not late_entry
        pred_funding = 0.0 if (exiting_now or late_entry) else forecast * notional_usdt
        pred_costs = planned_trade_cost_usdt
        self.db.upsert(
            "interval_predictions",
            {
                "funding_time_ms": inputs.funding_time_ms,
                "decision_id": decision_id,
                "decision_ts_ms": decision_ts_ms,
                "in_position": in_position_after and not late_entry,
                "hypothetical": hypothetical,
                "notional_usdt": notional_usdt,
                "nowcast_rate": decision.rates.predicted,
                "trailing_mean": decision.rates.trailing_mean,
                "forecast_rate": forecast,
                "pred_funding_usdt": pred_funding,
                "pred_costs_usdt": pred_costs,
                "pred_net_usdt": pred_funding - pred_costs,
                "status": "pending",
                "data": {"action": decision.action.value, "reason": decision.reason},
            },
            "funding_time_ms",
        )
        if decision.predicted_net_horizon_usdt is not None:
            self.db.upsert(
                "horizon_predictions",
                {
                    "decision_id": decision_id,
                    "decision_ts_ms": decision_ts_ms,
                    "funding_time_ms": inputs.funding_time_ms,
                    "action": decision.action.value,
                    "in_position": inputs.in_position,
                    "notional_usdt": notional_usdt,
                    "forecast_rate": forecast,
                    "n_intervals": decision.n_hold,
                    "pred_funding_usdt": decision.expected_funding_hold_usdt,
                    "pred_cost_usdt": inputs.round_trip_cost_usdt,
                    "pred_net_usdt": decision.predicted_net_horizon_usdt,
                    "realised_funding_usdt": 0.0,
                    "intervals_realised": 0,
                    "status": "pending",
                },
                "decision_id",
            )

    # ---- at settlement --------------------------------------------------------------------
    def on_settled_rate(self, funding_time_ms: int, rate: float, actual_funding_usdt: float | None, interval_ms: int) -> None:
        """Book the realised side once the SETTLED rate for T is known.

        actual_funding_usdt is the cash actually credited (None if flat at T).
        """
        rows = self.db.query("SELECT * FROM interval_predictions WHERE funding_time_ms=?", (funding_time_ms,))
        if rows:
            rec = rows[0]
            if rec["hypothetical"]:
                realised_funding = rate * rec["notional_usdt"]
            else:
                realised_funding = actual_funding_usdt if actual_funding_usdt is not None else 0.0
            self.db.conn.execute(
                "UPDATE interval_predictions SET realised_rate=?, realised_funding_usdt=? WHERE funding_time_ms=?",
                (rate, realised_funding, funding_time_ms),
            )
        self.db.conn.execute(
            "UPDATE interval_predictions SET next_realised_rate=? WHERE funding_time_ms=?",
            (rate, funding_time_ms - interval_ms),
        )
        pending = self.db.query(
            "SELECT decision_id, funding_time_ms, n_intervals, notional_usdt, realised_funding_usdt, intervals_realised, pred_cost_usdt "
            "FROM horizon_predictions WHERE status='pending' AND funding_time_ms<=?",
            (funding_time_ms,),
        )
        for h in pending:
            window_end = h["funding_time_ms"] + (h["n_intervals"] - 1) * interval_ms
            if funding_time_ms > window_end:
                continue
            funding = h["realised_funding_usdt"] + rate * h["notional_usdt"]
            done = h["intervals_realised"] + 1
            status = "realised" if done >= h["n_intervals"] else "pending"
            net = funding - h["pred_cost_usdt"] if status == "realised" else None
            self.db.conn.execute(
                "UPDATE horizon_predictions SET realised_funding_usdt=?, intervals_realised=?, status=?, realised_net_usdt=? WHERE decision_id=?",
                (funding, done, status, net, h["decision_id"]),
            )

    def finalize_intervals(self, before_funding_time_ms: int) -> int:
        """Close interval rows whose window has ended: realised costs = all trades attributed to T."""
        rows = self.db.query(
            "SELECT funding_time_ms, realised_funding_usdt FROM interval_predictions "
            "WHERE status='pending' AND realised_rate IS NOT NULL AND funding_time_ms<?",
            (before_funding_time_ms,),
        )
        for r in rows:
            t = r["funding_time_ms"]
            costs = self.db.scalar(
                "SELECT COALESCE(SUM(fees_usdt + slippage_usdt), 0) FROM trades WHERE interval_funding_time_ms=?", (t,)
            )
            funding = r["realised_funding_usdt"] or 0.0
            self.db.conn.execute(
                "UPDATE interval_predictions SET realised_costs_usdt=?, realised_net_usdt=?, status='realised' WHERE funding_time_ms=?",
                (costs, funding - costs, t),
            )
        return len(rows)

    # ---- round trips -----------------------------------------------------------------------
    def open_round_trip(self, *, round_trip_id: str, entry_ts_ms: int, decision_id: str, decision: Decision, inputs: DecisionInputs, notional_usdt: float, equity_before_usdt: float) -> None:
        per_interval = (decision.rates.conservative or 0.0) * notional_usdt
        self.db.upsert(
            "round_trips",
            {
                "round_trip_id": round_trip_id,
                "entry_ts_ms": entry_ts_ms,
                "entry_decision_id": decision_id,
                "notional_usdt": notional_usdt,
                "pred_net_horizon_usdt": decision.predicted_net_horizon_usdt,
                "pred_funding_per_interval_usdt": per_interval,
                "pred_round_trip_cost_usdt": inputs.round_trip_cost_usdt,
                "status": "open",
                "data": {"equity_before_usdt": equity_before_usdt, "n_hold": decision.n_hold},
            },
            "round_trip_id",
        )

    def close_round_trip(self, *, round_trip_id: str, exit_ts_ms: int, equity_after_usdt: float, exit_reason: str) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM round_trips WHERE round_trip_id=?", (round_trip_id,))
        if not rows:
            return None
        rt = rows[0]
        data = json.loads(rt["data"]) if rt["data"] else {}
        funding = self.db.scalar(
            "SELECT COALESCE(SUM(amount_usdt), 0) FROM funding_events WHERE status='settled' AND funding_time_ms>=? AND funding_time_ms<=? AND perp_qty != 0",
            (rt["entry_ts_ms"], exit_ts_ms),
        )
        held = self.db.scalar(
            "SELECT COUNT(*) FROM funding_events WHERE funding_time_ms>=? AND funding_time_ms<=? AND perp_qty != 0",
            (rt["entry_ts_ms"], exit_ts_ms),
        )
        costs = self.db.scalar("SELECT COALESCE(SUM(fees_usdt + slippage_usdt), 0) FROM trades WHERE round_trip_id=?", (round_trip_id,))
        realised = equity_after_usdt - data.get("equity_before_usdt", equity_after_usdt)
        basis = realised - funding + costs
        self.db.conn.execute(
            "UPDATE round_trips SET exit_ts_ms=?, intervals_held=?, funding_usdt=?, costs_usdt=?, basis_pnl_usdt=?, realised_net_usdt=?, exit_reason=?, status='closed' WHERE round_trip_id=?",
            (exit_ts_ms, held, funding, costs, basis, realised, exit_reason, round_trip_id),
        )
        return {"funding": funding, "costs": costs, "basis": basis, "realised": realised, "intervals_held": held}
