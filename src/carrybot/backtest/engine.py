"""Backtest segment: replays 1-minute history through the SAME decision, cost,
ledger, margin, risk and reliability code as the live bot.

Differences from live (all forced by the data, all conservative):
- No historical order books: fills walk a synthetic book priced at
  assumed half-spread + extra slippage around the bar price.
- Sub-minute timing cannot be resolved: decisions use the previous bar's close,
  fills use the decision bar's open, and the second leg of every two-leg trade
  is charged an adverse `leg_risk_bps` move (recorded as leg risk).
- The predicted funding rate is reconstructed from premium-index klines.
- Margin checks use the bar's HIGH mark price (worst case for the short).
- After a kill switch the bot stays flat for `kill_cooldown_intervals`
  decision points instead of waiting for a human reset.

Backtest-only levers (idea 2):
- `execution.perp_order_type: maker_hedge`: the futures leg rests at the touch
  and fills only when a later bar trades THROUGH the price; the spot leg is then
  hedged as taker. Unfilled orders cross as taker after the timeout.
- `programme.idle_capital: aud`: flat capital stays in AUD earning the cash
  rate of the day; every entry/exit pays the AUD<->USDT conversion costs and
  entries wait for the transfer delay.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

from carrybot.backtest.data import HistoricalData
from carrybot.backtest.fx_history import FxSeries
from carrybot.backtest.predicted import PredictedRates
from carrybot.config import BPS, PCT, Config
from carrybot.costs.fx import aud_to_usdt, usdt_to_aud
from carrybot.costs.model import CostModel, round_down, round_up, target_perp_qty
from carrybot.costs.slippage import slippage_cost, synthetic_snapshot
from carrybot.events import ListEventSink
from carrybot.models import FundingRecord, FxQuote, InstrumentRules, LegFill, Market, OrderIntent, Side, TradeResult
from carrybot.reliability.tracker import ReliabilityTracker
from carrybot.sim.execution import order_legs, simulate_leg
from carrybot.sim.funding import funding_payment
from carrybot.sim.ledger import Portfolio, risk_free_accrual
from carrybot.sim.margin import build_tiers, deleverage_qty, liquidation_price, margin_state, required_topup
from carrybot.sim.risk import RiskInputs, RiskState, evaluate_risk, fire_kill, reset_kill
from carrybot.storage.db import Database
from carrybot.strategy.carry import Action, DecisionInputs, StrategyState, advance_state, decide
from carrybot.strategy.rebalance import rebalance_intent
from carrybot.timeutil import DAYS_PER_YEAR, MS_PER_DAY, MS_PER_H, MS_PER_MIN, MS_PER_S

DUST_USDT = 1.0  # USDT equity below this is dust (left on the exchange in idle-AUD mode)


@dataclass
class SegmentResult:
    name: str
    start_ms: int
    end_ms: int
    db: Database
    summary: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)


class BacktestSegment:
    module = "carry"

    def __init__(self, cfg: Config, data: HistoricalData, pred: PredictedRates | None, fx: FxSeries, start_idx: int, end_idx: int, name: str):
        self.cfg, self.data, self.pred, self.fx = cfg, data, pred, fx
        self.start_idx, self.end_idx, self.name = start_idx, end_idx, name
        self.db = Database(":memory:")
        self.events = ListEventSink()
        self.tracker = ReliabilityTracker(self.db, cfg)
        self.cost_model = CostModel(cfg.fees, cfg.execution, cfg.strategy)
        self.tiers = build_tiers(cfg.margin.maintenance_tiers)
        self.kill_cfg = cfg.kill_switch  # the basis module swaps in its own widening limit
        f = cfg.exchange.fallback_instrument
        self.rules = InstrumentRules(f.spot_qty_step, f.spot_min_notional_usdt, f.perp_qty_step, f.perp_min_notional_usdt,
                                     int(f.funding_interval_hours * MS_PER_H), "backtest_config")
        self.venue, self.sym = "binance-history", cfg.exchange.binance.perp_symbol
        b = cfg.backtest
        self.half_spread = {Market.SPOT: b.assumed_half_spread_bps_spot, Market.PERP: b.assumed_half_spread_bps_perp}
        self.lead_ms = int(cfg.strategy.decision_lead_s * MS_PER_S)
        self.lead_minute_ms = self.lead_ms // MS_PER_MIN * MS_PER_MIN
        self.ss, self.rs = StrategyState(), RiskState()
        self.portfolio: Portfolio | None = None
        self.programme: dict[str, Any] = {}
        self._n = 0
        self.cooldown_seen = 0
        self.pending_deleverage = False
        self.pending_entry: dict[str, Any] | None = None
        self.last_px: dict[str, float] = {}
        sched = [(int(datetime.fromisoformat(pt.from_).replace(tzinfo=UTC).timestamp() * MS_PER_S), pt.rate_pct)
                 for pt in cfg.benchmark.backtest_cash_rate_history]
        self.rate_sched_t = [t for t, _ in sched]
        self.rate_sched_r = [r for _, r in sched]
        self.rf_hist_factor = 1.0
        self.rf_hist_last_t: int | None = None
        # idle-capital-in-AUD state
        self.aud_mode = cfg.programme.idle_capital == "aud"
        self.aud_cash = 0.0
        self.aud_last_t: int | None = None
        self.aud_interest = 0.0
        self.conv_cost_aud = 0.0
        # FX P&L accrued on the USDT actually held, sample by sample
        self.fx_pnl_aud = 0.0
        self.fx_prev: float | None = None
        self.usdt_exposure_prev = 0.0
        self.counters = {"topups": 0, "deleverages": 0, "liquidations": 0, "kills": 0, "missed_decisions": 0, "alerts": 0,
                         "mark_proxied_minutes": 0, "maker_fills": 0, "maker_timeouts": 0, "conversions": 0}

    # ---- price accessors (overridden by the basis module) ------------------------------
    def _id(self) -> str:
        self._n += 1
        return f"{self.name[:2]}{self._n:07d}"

    def _px(self, arr: np.ndarray, i: int) -> float | None:
        v = arr[i] if 0 <= i < self.data.n else math.nan
        return float(v) if math.isfinite(v) else None

    def _fut(self, which: str, i: int) -> float | None:
        """Price of the futures leg: o/h/l/c of the perpetual."""
        d = self.data
        return self._px({"o": d.perp_o, "h": d.perp_h, "l": d.perp_l, "c": d.perp_c}[which], i)

    def _mark(self, i: int, which: str) -> float | None:
        """Mark price from the archive; where Binance's mark/premium archive has
        missing days (it does, e.g. 2021-07-24..27) the futures price stands in."""
        d = self.data
        v = self._px({"o": d.mark_o, "h": d.mark_h, "c": d.mark_c}[which], i)
        if v is not None:
            return v
        alt = self._fut("o" if which == "o" else "c", i)
        if alt is not None:
            self.counters["mark_proxied_minutes"] += 1
        return alt

    def _fut_symbol(self) -> str:
        return self.sym

    def _fxq(self, t: int) -> FxQuote:
        mid = self.fx.rate_for(t)
        h = mid * self.cfg.backtest.fx_assumed_half_spread_pct / PCT
        return FxQuote("history", mid - h, mid + h, t)

    @property
    def holding(self) -> bool:
        return self.portfolio is not None and self.portfolio.is_open(self.rules.spot_qty_step)

    def _snap(self, market: Market, price: float, t: int):
        sym = self.sym if market is Market.SPOT else self._fut_symbol()
        return synthetic_snapshot(self.venue, market, sym, price, self.half_spread[market], self.cfg.backtest.extra_slippage_bps, t)

    def _exact_book(self, market: Market, price: float, t: int):
        """A book at exactly `price` (a resting limit order filled at its own price)."""
        return synthetic_snapshot(self.venue, market, self._fut_symbol(), price, 0.0, 0.0, t)

    # ---- AUD / FX bookkeeping ------------------------------------------------------------
    def _cash_rate_at(self, t: int) -> float:
        k = bisect.bisect_right(self.rate_sched_t, t) - 1
        return self.rate_sched_r[max(k, 0)]

    def _accrue_aud(self, t: int) -> None:
        """Idle AUD earns the RBA cash rate of the day (daily compounding)."""
        if self.aud_last_t is None:
            self.aud_last_t = t
            return
        if t > self.aud_last_t:
            if self.aud_cash > 0:
                days = (t - self.aud_last_t) / MS_PER_DAY
                gain = self.aud_cash * ((1.0 + self._cash_rate_at(self.aud_last_t) / PCT / DAYS_PER_YEAR) ** days - 1.0)
                self.aud_cash += gain
                self.aud_interest += gain
            self.aud_last_t = t

    def _accrue_fx(self, t: int, equity_usdt: float) -> None:
        fx = self.fx.rate_for(t)
        if self.fx_prev is not None:
            self.fx_pnl_aud += self.usdt_exposure_prev * (fx - self.fx_prev)
        self.fx_prev = fx
        self.usdt_exposure_prev = equity_usdt

    def _equity_now(self, i: int) -> float:
        spot, mark, _ = self._value_now(i)
        return self.portfolio.value(spot, mark).equity_usdt if spot and mark else self.portfolio.spot_usdt

    def _fund_from_aud(self, i: int, t: int) -> float:
        """Convert all idle AUD to USDT on the exchange. Returns USDT received."""
        self._accrue_aud(t)
        if self.aud_cash <= 0:
            return 0.0
        self._accrue_fx(t, self._equity_now(i))
        conv = aud_to_usdt(self.aud_cash, self._fxq(t), self.cfg.fx)
        self.aud_cash = 0.0
        self.conv_cost_aud += conv.cost_aud
        self.counters["conversions"] += 1
        self.portfolio.deposit_usdt(conv.amount_out)
        self.usdt_exposure_prev = self._equity_now(i)
        return conv.amount_out

    def _return_to_aud(self, i: int, t: int) -> None:
        """Bring all free USDT back to AUD after a full exit."""
        p = self.portfolio
        if p.spot_usdt <= DUST_USDT:
            return
        self._accrue_aud(t)
        self._accrue_fx(t, self._equity_now(i))
        usdt = p.withdraw_usdt(p.spot_usdt)
        conv = usdt_to_aud(usdt, self._fxq(t), self.cfg.fx)
        self.aud_cash += conv.amount_out
        self.conv_cost_aud += conv.cost_aud
        self.counters["conversions"] += 1
        self.usdt_exposure_prev = self._equity_now(i)

    def _conversion_costs_usdt(self, t: int, usdt_amount: float) -> tuple[float, float]:
        """(AUD->USDT cost, USDT->AUD cost) in USDT for a round trip of `usdt_amount`."""
        q = self._fxq(t)
        aud_in = usdt_amount * q.ask / (1.0 - self.cfg.fx.conversion_fee) if usdt_amount > 0 else 0.0
        c_in = aud_to_usdt(aud_in, q, self.cfg.fx).cost_aud / q.mid if aud_in > 0 else 0.0
        c_out = usdt_to_aud(usdt_amount, q, self.cfg.fx).cost_aud / q.mid if usdt_amount > 0 else 0.0
        return c_in, c_out

    # ---- programme start --------------------------------------------------------------------
    def _start_programme(self, start_t: int) -> None:
        cfg = self.cfg
        q = self._fxq(start_t)
        if self.aud_mode:
            self.aud_cash = cfg.programme.starting_capital_aud
            self.aud_last_t = start_t
            self.portfolio = Portfolio(initial_usdt=0.0, spot_usdt=0.0)
            initial, onramp = 0.0, 0.0
        else:
            conv = aud_to_usdt(cfg.programme.starting_capital_aud, q, cfg.fx)
            self.portfolio = Portfolio(initial_usdt=conv.amount_out, spot_usdt=conv.amount_out)
            initial, onramp = conv.amount_out, conv.cost_aud
            self.conv_cost_aud += conv.cost_aud
            self.counters["conversions"] += 1
        self.programme = {"start_ms": start_t, "start_capital_aud": cfg.programme.starting_capital_aud, "initial_usdt": initial,
                          "start_fx_mid": q.mid, "onramp_cost_aud": onramp}
        self.fx_prev = q.mid
        self.usdt_exposure_prev = initial

    def _update_last_px(self, i: int) -> None:
        d = self.data
        for name, v in (("spot", self._px(d.spot_c, i - 1)), ("perp", self._fut("c", i - 1)), ("mark", self._px(d.mark_c, i - 1))):
            if v is not None:
                self.last_px[name] = v
        if "mark" not in self.last_px and "perp" in self.last_px:
            self.last_px["mark"] = self.last_px["perp"]

    # ---- main loop ----------------------------------------------------------------------
    def run(self) -> SegmentResult:
        d, cfg = self.data, self.cfg
        start_t = d.time(self.start_idx)
        self._start_programme(start_t)
        ft = d.funding_t
        k = int(np.searchsorted(ft, start_t))
        warm = range(max(0, k - cfg.funding.history_load_n), k)
        self.db.add_settled_rates([FundingRecord(self.sym, int(ft[j]), float(d.funding_rate[j]), None) for j in warm])
        sample_every = cfg.backtest.equity_sample_minutes
        next_sample = self.start_idx
        i = self.start_idx
        with self.db.tx():
            while i < self.end_idx:
                t = d.time(i)
                self._update_last_px(i)
                T = int(ft[k]) if k < len(ft) else None
                if T is not None and t == T:
                    self._settle(k, i)
                    k += 1
                    T = int(ft[k]) if k < len(ft) else None
                self._bar_open(i, t, T)
                if T is not None and t == T - self.lead_minute_ms:
                    self._decide(i, t, T, k)
                if self.holding:
                    self._risk(i, t)
                if i >= next_sample:
                    self._sample(i, t)
                    next_sample = i + sample_every
                if self._busy():
                    i += 1
                    continue
                targets = [self.end_idx]
                if T is not None:
                    targets += [d.idx(T - self.lead_minute_ms), d.idx(T)]
                nxt = min([x for x in targets if x > i] or [i + 1])
                while next_sample < nxt:
                    self._sample(next_sample, d.time(next_sample))
                    next_sample += sample_every
                i = nxt
            self._sample(self.end_idx - 1, d.time(self.end_idx - 1))
        return SegmentResult(self.name, start_t, d.time(self.end_idx), self.db, self._summary(), self.events.events)

    def _busy(self) -> bool:
        return bool(self.holding or self.rs.flatten_pending or self.ss.pending_exit or self.pending_deleverage or self.pending_entry)

    # ---- funding ---------------------------------------------------------------------------
    def _settle(self, k: int, i: int) -> None:
        d, p = self.data, self.portfolio
        T, rate = int(d.funding_t[k]), float(d.funding_rate[k])
        mark = self._mark(i, "o") or self.last_px.get("mark")
        qty = p.perp_qty
        amount = funding_payment(qty, mark, rate) if qty and mark else 0.0
        if amount:
            p.apply_funding(amount)
        self.db.upsert("funding_events", {"funding_time_ms": T, "perp_qty": qty, "status": "settled", "rate": rate, "mark_price": mark,
                                          "mark_source": "mark_kline_open", "amount_usdt": amount, "settled_ms": T}, "funding_time_ms")
        self.db.add_settled_rates([FundingRecord(self.sym, T, rate, mark)])
        self.tracker.on_settled_rate(T, rate, amount if qty else None, self._interval_ms(k))

    def _interval_ms(self, k: int) -> int:
        if self.pred is not None and 0 <= k < len(self.pred.interval_ms) and self.pred.interval_ms[k]:
            return int(self.pred.interval_ms[k])
        return self.rules.funding_interval_ms

    # ---- decisions ---------------------------------------------------------------------------
    def _deployable_usdt(self, t: int, equity: float) -> float:
        """Capital the next entry can use: USDT on the exchange, plus idle AUD (after conversion) in AUD mode."""
        if self.aud_mode and self.aud_cash > 0:
            self._accrue_aud(t)
            return equity + aud_to_usdt(self.aud_cash, self._fxq(t), self.cfg.fx).amount_out
        return equity

    def _decide(self, i: int, t: int, T: int, k: int) -> None:
        d, p, ss, cfg = self.data, self.portfolio, self.ss, self.cfg
        spot, perp, mark = self._px(d.spot_c, i - 1), self._fut("c", i - 1), self._mark(i - 1, "c")
        predicted = self._px(self.pred.per_minute, i)
        if None in (spot, perp, mark, predicted):
            self.counters["missed_decisions"] += 1
            return  # stale data: no decision (same as live)
        trailing = [r["rate"] for r in self.db.recent_settled_rates(cfg.strategy.trailing_settled_n, before_ms=T)]
        spot_snap, perp_snap = self._snap(Market.SPOT, spot, t), self._snap(Market.PERP, perp, t)
        equity = p.value(spot, mark).equity_usdt
        rt = None
        holding = self.holding
        conv_in = conv_out = 0.0
        if holding:
            qty = abs(p.perp_qty)
            exit_cost = self.cost_model.exit_estimate(spot_snap, perp_snap, round_down(p.spot_btc, self.rules.spot_qty_step), qty).total_usdt
            rt = self.cost_model.round_trip(spot_snap, perp_snap, qty, self.rules)
            if self.aud_mode:
                _, conv_out = self._conversion_costs_usdt(t, equity)
                exit_cost += conv_out
        else:
            capital = self._deployable_usdt(t, equity)
            qty = target_perp_qty(capital, perp, cfg.position, cfg.fees, self.rules)
            rt = self.cost_model.round_trip(spot_snap, perp_snap, qty, self.rules) if qty > 0 else None
            exit_cost = rt.exit.total_usdt if rt else 0.0
            if self.aud_mode and self.aud_cash > 0:
                conv_in, conv_out = self._conversion_costs_usdt(t, capital)
                exit_cost += conv_out
        rt_total = (rt.total_usdt if rt else 0.0) + conv_in + conv_out
        inputs = DecisionInputs(T, self._interval_ms(k), predicted, trailing, holding, ss.intervals_held, ss.intervals_since_exit,
                                ss.consecutive_negative, qty * mark, rt_total, exit_cost, halted=self.rs.halted)
        decision = decide(inputs, cfg.strategy)
        did = self._id()
        planned = (rt.entry.total_usdt + conv_in) if decision.action is Action.ENTER and rt else (exit_cost if decision.action is Action.EXIT else 0.0)
        in_after = (holding and decision.action is not Action.EXIT) or decision.action is Action.ENTER or (decision.action is Action.EXIT and decision.defer_exit)
        delay_ms = int(cfg.programme.idle_aud_transfer_delay_minutes * MS_PER_MIN) if (self.aud_mode and conv_in > 0) else 0
        funding_at_t = t + delay_ms < T
        notional = qty * mark
        ref = cfg.reliability.reference_notional_usdt or notional
        self.db.add_decision(did, t, T, decision.action.value, decision.reason, {"predicted": predicted})
        self.tracker.finalize_intervals(T)
        self.tracker.record_decision(decision_id=did, decision=decision, inputs=inputs, decision_ts_ms=t, in_position_after=in_after,
                                     notional_usdt=notional if in_after else ref, planned_trade_cost_usdt=planned, funding_at_t=funding_at_t)
        advance_state(ss, decision)
        ss.last_decision_funding_time_ms = T
        if self.rs.halted:
            self.cooldown_seen += 1
            if self.cooldown_seen >= cfg.backtest.kill_cooldown_intervals and not self.rs.flatten_pending:
                self.events.emit("kill_reset", "backtest cooldown elapsed: kill switch reset", ts_ms=t)
                reset_kill(self.rs)
                self.cooldown_seen = 0
        if decision.action is Action.ENTER and rt is not None:
            if self.aud_mode and self.aud_cash > 0:
                self._fund_from_aud(i, t)
            if delay_ms > 0:
                self.pending_entry = {"execute_at_ms": t + delay_ms, "decision_id": did, "decision": decision, "inputs": inputs, "T": T}
            else:
                self._enter(i, t, T, did, decision, inputs, qty, rt, equity)
        elif decision.action is Action.EXIT:
            if decision.defer_exit:
                ss.pending_exit = {"execute_at_ms": T + int(cfg.strategy.post_funding_exit_delay_s * MS_PER_S), "reason": decision.reason,
                                   "decision_id": did, "interval_t": T}
            else:
                self._exit(i, t, "exit", decision.reason, did, T)

    def _enter_pending(self, i: int, t: int) -> None:
        """Funds have arrived (idle-AUD mode): size on today's prices and enter."""
        pe = self.pending_entry
        d, p, cfg = self.data, self.portfolio, self.cfg
        spot, perp, mark = self._px(d.spot_c, i - 1), self._fut("c", i - 1), self._mark(i - 1, "c")
        if None in (spot, perp, mark):
            return  # wait for data
        self.pending_entry = None
        equity = p.value(spot, mark).equity_usdt
        qty = target_perp_qty(equity, perp, cfg.position, cfg.fees, self.rules)
        if qty <= 0:
            self._return_to_aud(i, t)
            return
        rt = self.cost_model.round_trip(self._snap(Market.SPOT, spot, t), self._snap(Market.PERP, perp, t), qty, self.rules)
        self._enter(i, t, pe["T"], pe["decision_id"], pe["decision"], pe["inputs"], qty, rt, equity)

    def _enter(self, i, t, T, did, decision, inputs, qty, rt, equity) -> None:
        p, cfg = self.portfolio, self.cfg
        spot_now, mark_now, _ = self._value_now(i)
        if spot_now and mark_now:
            equity = p.value(spot_now, mark_now).equity_usdt  # includes any USDT just deposited
        spot_cost = rt.spot_buy_qty * rt.entry.legs[0].vwap
        deployable = equity * (1.0 - cfg.position.cash_reserve_pct / PCT)
        fut_target = max(deployable - spot_cost, qty * rt.entry.legs[1].vwap / cfg.position.leverage * (1.0 + cfg.fees.perp_fee_rate))
        if fut_target > p.fut_wallet:
            p.transfer_spot_to_futures(fut_target - p.fut_wallet + cfg.margin.transfer_fee_usdt, cfg.margin.transfer_fee_usdt)
        rid = self._id()
        trade = self._execute([OrderIntent(Market.SPOT, Side.BUY, rt.spot_buy_qty), OrderIntent(Market.PERP, Side.SELL, qty)],
                              "entry", decision.reason, T, Market(cfg.execution.entry_first_leg), i, did, rid)
        if trade is None:
            return
        self.ss.intervals_held, self.ss.round_trip_id, self.ss.entry_decision_id, self.ss.intervals_since_exit = 0, rid, did, None
        self.tracker.open_round_trip(round_trip_id=rid, entry_ts_ms=t, decision_id=did, decision=decision, inputs=inputs,
                                     notional_usdt=inputs.notional_usdt, equity_before_usdt=equity)

    def _exit(self, i: int, t: int, kind: str, reason: str, did: str | None, interval_t: int) -> None:
        p, cfg = self.portfolio, self.cfg
        intents = []
        if p.perp_qty:
            intents.append(OrderIntent(Market.PERP, Side.BUY if p.perp_qty < 0 else Side.SELL, abs(p.perp_qty)))
        sq = round_down(p.spot_btc, self.rules.spot_qty_step)
        if sq > 0:
            intents.append(OrderIntent(Market.SPOT, Side.SELL, sq))
        if intents and self._execute(intents, kind, reason, interval_t, Market(cfg.execution.exit_first_leg), i, did, self.ss.round_trip_id) is None:
            return  # no prices this bar: try again next bar
        self._after_exit(i, t, reason)

    def _after_exit(self, i: int, t: int, reason: str) -> None:
        p, cfg = self.portfolio, self.cfg
        if p.fut_wallet > cfg.margin.transfer_fee_usdt:
            p.transfer_futures_to_spot(p.fut_wallet, cfg.margin.transfer_fee_usdt)
        if self.ss.round_trip_id:
            spot = self._px(self.data.spot_o, i) or self.last_px.get("spot")
            mark = self._mark(i, "o") or self.last_px.get("mark")
            self.tracker.close_round_trip(round_trip_id=self.ss.round_trip_id, exit_ts_ms=t,
                                          equity_after_usdt=p.value(spot, mark).equity_usdt, exit_reason=reason)
        ss = self.ss
        ss.round_trip_id, ss.entry_decision_id, ss.pending_exit = None, None, None
        ss.intervals_held, ss.intervals_since_exit = 0, 0
        if self.aud_mode:
            self._return_to_aud(i, t)

    # ---- execution ------------------------------------------------------------------------------
    def _execute(self, intents: list[OrderIntent], kind: str, reason: str, interval_t: int, first: Market, i: int,
                 did: str | None, rid: str | None) -> TradeResult | None:
        if self.cfg.execution.perp_order_type == "maker_hedge" and kind in ("entry", "exit") and len(intents) == 2:
            return self._execute_maker(intents, kind, reason, interval_t, i, did, rid)
        return self._execute_taker(intents, kind, reason, interval_t, first, i, did, rid)

    def _book_trade(self, trade: TradeResult, spot_before: float, spot_after: float, did: str | None, rid: str | None, i: int, interval_t: int) -> None:
        p = self.portfolio
        p.mark_delta(spot_before)
        for leg in trade.legs:
            p.apply_fill(leg)
        p.add_leg_risk(trade.leg_risk_usdt)
        p.mark_delta(spot_after)
        self.db.add_trade(trade, did, rid)
        if trade.kind != "rebalance" and p.perp_qty:
            self._maybe_rebalance(i, interval_t)

    def _execute_taker(self, intents: list[OrderIntent], kind: str, reason: str, interval_t: int, first: Market, i: int,
                       did: str | None, rid: str | None) -> TradeResult | None:
        d, cfg = self.data, self.cfg
        t = d.time(i)
        fill_px = {Market.SPOT: self._px(d.spot_o, i), Market.PERP: self._fut("o", i)}
        # Decision price per leg = the last close before this bar. If that bar is
        # missing (data gap), the action is decided at the first fresh bar, like the
        # live bot does: use this bar's open. Never a stale pre-gap price.
        dec_px = {Market.SPOT: self._px(d.spot_c, i - 1) or fill_px[Market.SPOT], Market.PERP: self._fut("c", i - 1) or fill_px[Market.PERP]}
        legs = order_legs(intents, first)
        if any(fill_px[x.market] is None or dec_px[x.market] is None for x in legs):
            return None
        trade = TradeResult(self._id(), kind, reason, t, interval_t)
        ex = cfg.execution
        for idx, intent in enumerate(legs):
            ref = fill_px[intent.market]
            if idx == 1:
                ref *= 1.0 + intent.side.sign * cfg.backtest.leg_risk_bps / BPS  # adverse move while waiting
            t_fill = t + ex.latency_ms + (ex.leg_gap_ms + (ex.latency_ms if ex.leg_mode == "sequential" else 0) if idx == 1 else 0)
            leg = simulate_leg(intent, trade_id=trade.trade_id, fill_id=self._id(), leg_index=idx,
                               decision_snap=self._snap(intent.market, dec_px[intent.market], t),
                               fill_snap=self._snap(intent.market, ref, t_fill), decision_ts_ms=t, fill_ts_ms=t_fill, cfg=cfg, book_age_ms=0)
            trade.legs.append(leg)
            if idx == 1:
                trade.leg_risk_usdt = slippage_cost(intent.side, ref, fill_px[intent.market], intent.qty)
        self._book_trade(trade, dec_px[Market.SPOT] or 0.0, fill_px[Market.SPOT] or 0.0, did, rid, i, interval_t)
        return trade

    def _execute_maker(self, intents: list[OrderIntent], kind: str, reason: str, interval_t: int, i: int,
                       did: str | None, rid: str | None) -> TradeResult | None:
        """Futures leg rests at the touch; spot is hedged as taker once it fills.

        Fill rule on 1m bars: a later bar must trade THROUGH the limit price by
        `maker_trade_through_bps` (touching it is not enough: queue position).
        The spot hedge is priced at the fill's futures price x the decision-time
        spot/futures ratio, moved adversely by leg_risk_bps.
        """
        d, cfg = self.data, self.cfg
        ex = cfg.execution
        fut = next(x for x in intents if x.market is Market.PERP)
        spot = next(x for x in intents if x.market is Market.SPOT)
        t = d.time(i)
        dec_f = self._fut("c", i - 1) or self._fut("o", i)
        dec_s = self._px(d.spot_c, i - 1) or self._px(d.spot_o, i)
        if dec_f is None or dec_s is None:
            return None
        hs = self.half_spread[Market.PERP] / BPS
        limit = dec_f * (1.0 + hs) if fut.side is Side.SELL else dec_f * (1.0 - hs)
        through = ex.maker_trade_through_bps / BPS
        last = min(i + ex.maker_timeout_minutes, self.end_idx)
        filled = None
        for j in range(i, last):
            if fut.side is Side.SELL:
                hi = self._fut("h", j)
                ok = hi is not None and hi >= limit * (1.0 + through)
            else:
                lo = self._fut("l", j)
                ok = lo is not None and lo <= limit * (1.0 - through)
            if ok:
                filled = j
                break
        if filled is None:
            self.counters["maker_timeouts"] += 1
            j = min(last, self.end_idx - 1)
            return self._execute_taker(intents, kind, reason + " (maker order timed out, crossed as taker)", interval_t, Market.PERP, j, did, rid)
        self.counters["maker_fills"] += 1
        t_fill = d.time(filled) + MS_PER_MIN // 2
        trade = TradeResult(self._id(), kind, reason, t, interval_t)
        fut_leg = simulate_leg(fut, trade_id=trade.trade_id, fill_id=self._id(), leg_index=0,
                               decision_snap=self._snap(Market.PERP, dec_f, t), fill_snap=self._exact_book(Market.PERP, limit, t_fill),
                               decision_ts_ms=t, fill_ts_ms=t_fill, cfg=cfg, book_age_ms=0, liquidity="maker")
        ref_s = limit * dec_s / dec_f
        adj = ref_s * (1.0 + spot.side.sign * cfg.backtest.leg_risk_bps / BPS)
        t_hedge = t_fill + ex.latency_ms
        spot_leg = simulate_leg(spot, trade_id=trade.trade_id, fill_id=self._id(), leg_index=1,
                                decision_snap=self._snap(Market.SPOT, dec_s, t), fill_snap=self._snap(Market.SPOT, adj, t_hedge),
                                decision_ts_ms=t, fill_ts_ms=t_hedge, cfg=cfg, book_age_ms=0)
        trade.legs = [fut_leg, spot_leg]
        trade.leg_risk_usdt = slippage_cost(spot.side, adj, ref_s, spot.qty)
        self._book_trade(trade, dec_s, adj, did, rid, filled, interval_t)
        return trade

    def _maybe_rebalance(self, i: int, interval_t: int) -> None:
        p = self.portfolio
        spot = self._px(self.data.spot_o, i)
        mark = self._mark(i, "o") or self.last_px.get("mark")
        if spot is None or mark is None:
            return
        intent, _ = rebalance_intent(p.net_delta_btc, abs(p.perp_qty) * mark, spot, self.cfg.rebalance, self.cfg.fees, self.rules, p.spot_btc)
        if intent is not None:
            self._execute_taker([intent], "rebalance", "delta beyond threshold", interval_t, intent.market, i, None, self.ss.round_trip_id)

    # ---- bar-open actions --------------------------------------------------------------------
    def _bar_open(self, i: int, t: int, next_t: int | None) -> None:
        interval_t = next_t if next_t is not None else t
        if self.rs.flatten_pending:
            if not self.holding:
                self.rs.flatten_pending = False
            else:
                self._exit(i, t, "kill_exit", f"kill switch: {self.rs.halt_reason}", None, interval_t)
                if not self.holding:
                    self.rs.flatten_pending = False
        pe = self.ss.pending_exit
        if pe and t >= pe["execute_at_ms"]:
            self._exit(i, t, "exit", pe["reason"] + " (deferred until after funding)", pe["decision_id"], pe["interval_t"])
        if self.pending_entry and t >= self.pending_entry["execute_at_ms"]:
            if self.rs.halted:
                self.pending_entry = None
                self._return_to_aud(i, t)
            else:
                self._enter_pending(i, t)
        if self.pending_deleverage and self.holding:
            self._deleverage(i, interval_t)

    def _deleverage(self, i: int, interval_t: int) -> None:
        p, cfg = self.portfolio, self.cfg
        mark = self._mark(i, "o") or self.last_px.get("mark")
        spot = self._px(self.data.spot_o, i)
        if mark is None or spot is None:
            return
        cost_rate = cfg.fees.spot_fee_rate + cfg.fees.perp_fee_rate
        dq = deleverage_qty(p.fut_wallet, p.perp_qty, p.perp_entry, mark, spot, p.spot_btc, max(p.spot_usdt, 0.0), cost_rate,
                            cfg.margin, self.tiers, self.rules.perp_qty_step, self.rules.perp_min_notional / mark)
        self.pending_deleverage = False
        if dq <= 0:
            return
        sq = min(round_up(dq, self.rules.spot_qty_step), round_down(p.spot_btc, self.rules.spot_qty_step))
        if self._execute_taker([OrderIntent(Market.PERP, Side.BUY, dq), OrderIntent(Market.SPOT, Side.SELL, sq)], "forced_deleverage",
                               "margin top-up exceeded the spot reserve", interval_t, Market.PERP, i, None, self.ss.round_trip_id):
            p.transfer_spot_to_futures(max(p.spot_usdt, 0.0), cfg.margin.transfer_fee_usdt)
            self.counters["deleverages"] += 1
            self.events.emit("forced_deleverage", f"reduced both legs by {dq}", ts_ms=self.data.time(i))

    # ---- per-minute risk ---------------------------------------------------------------------------
    def _risk_basis_pct(self, i: int, spot: float, fut: float) -> float:
        return (fut / spot - 1.0) * PCT

    def _risk_predicted(self, i: int) -> float | None:
        return self._px(self.pred.per_minute, min(i + 1, self.data.n - 1)) if self.pred is not None else None

    def _dd_locked_adjustment(self, spot: float, mark: float) -> float:
        """Added to equity for the drawdown kill switch (zero for the funding carry)."""
        return 0.0

    def _risk(self, i: int, t: int) -> None:
        d, p, cfg = self.data, self.portfolio, self.cfg
        spot, fut = self._px(d.spot_c, i), self._fut("c", i)
        mark_c, mark_h = self._mark(i, "c"), self._mark(i, "h")
        fresh = None not in (spot, fut, mark_c, mark_h)
        close_t = t + MS_PER_MIN
        margin = None
        dd_metric = None
        basis = None
        if fresh:
            worst = mark_h if p.perp_qty < 0 else mark_c
            if p.perp_qty:
                margin = margin_state(p.fut_wallet, p.perp_qty, p.perp_entry, worst, p.spot_btc, cfg.margin, self.tiers)
            basis = self._risk_basis_pct(i, spot, fut)
            equity = p.spot_usdt + p.spot_btc * spot + p.fut_wallet + (p.perp_qty * (mark_c - p.perp_entry) if p.perp_qty else 0.0)
            fx_mid = self.fx.rate_for(t)
            equity += self._dd_locked_adjustment(spot, mark_c)
            dd_metric = (equity - p.initial_usdt) * fx_mid if cfg.kill_switch.drawdown_basis == "strategy" else equity * fx_mid + self.aud_cash
        actions = evaluate_risk(RiskInputs(close_t, fresh, self.holding, margin, basis, self._risk_predicted(i), dd_metric), self.rs, self.kill_cfg, cfg.margin)
        for a in actions:
            if a.kind == "kill" and not self.rs.halted:
                fire_kill(self.rs, a.reason, close_t, self.holding)
                self.cooldown_seen = 0
                self.counters["kills"] += 1
                self.events.emit("kill_switch", a.reason, ts_ms=close_t, **a.data)
            elif a.kind == "liquidate":
                self._liquidate(i, close_t)
            elif a.kind == "topup" and margin is not None:
                need = required_topup(margin, p.perp_qty, p.perp_entry, mark_h, p.spot_btc, cfg.margin, self.tiers)
                fee = cfg.margin.transfer_fee_usdt
                short = p.spot_usdt < need + fee
                moved = p.transfer_spot_to_futures(min(need + fee, max(p.spot_usdt, 0.0)), fee)
                if moved > 0:
                    self.counters["topups"] += 1
                    self.events.emit("forced_topup", f"moved {moved:.2f} USDT spot -> futures" + (" (reserve exhausted)" if short else ""), ts_ms=close_t)
                if short:
                    self.pending_deleverage = True  # re-check at the next bar; deleverage only if still needed
            elif a.kind == "alert":
                self.counters["alerts"] += 1

    def _liquidate(self, i: int, t: int) -> None:
        p, cfg = self.portfolio, self.cfg
        lp = liquidation_price(p.fut_wallet, p.perp_qty, p.perp_entry, self.tiers)
        px = lp if lp is not None else (self._mark(i, "h") or self.last_px["mark"])
        qty = abs(p.perp_qty)
        fee = qty * px * cfg.margin.liquidation_fee_pct / PCT
        tid = self._id()
        f = LegFill(self._id(), tid, Market.PERP, Side.BUY if p.perp_qty < 0 else Side.SELL, qty, px, t, t, px, px, px, "USDT", fee, fee,
                    0.0, 0.0, 0.0, 0.0, 0, False, False, 0, "liquidation", "liquidation", 0)
        p.apply_liquidation_fill(f)
        self.db.add_trade(TradeResult(tid, "liquidation", "margin ratio reached 100%", t, t, [f]), None, self.ss.round_trip_id)
        fire_kill(self.rs, "simulated exchange liquidation", t, self.holding)
        self.counters["liquidations"] += 1
        self.events.emit("liquidation", f"futures leg liquidated at {px:.2f}", ts_ms=t)

    # ---- equity & summary ---------------------------------------------------------------------------
    def _value_now(self, i: int) -> tuple[float | None, float | None, float | None]:
        d = self.data
        spot = self._px(d.spot_c, i) or self.last_px.get("spot")
        mark = self._mark(i, "c") or self.last_px.get("mark")
        fut = self._fut("c", i) or self.last_px.get("perp")
        return spot, mark, fut

    def _unwound_aud(self, i: int, t: int, equity: float) -> float:
        p = self.portfolio
        spot, _, fut = self._value_now(i)
        exit_cost = 0.0
        if self.holding and spot and fut:
            exit_cost = self.cost_model.exit_estimate(self._snap(Market.SPOT, spot, t), self._snap(Market.PERP, fut, t),
                                                      round_down(p.spot_btc, self.rules.spot_qty_step), abs(p.perp_qty)).total_usdt
        usdt = max(equity - exit_cost, 0.0)
        on_exchange = usdt_to_aud(usdt, self._fxq(t), self.cfg.fx).amount_out if usdt > DUST_USDT else 0.0
        return self.aud_cash + on_exchange

    def _rf_hist(self, t: int) -> float:
        """Cash benchmark at the RBA rate of the day (daily compounding)."""
        if self.rf_hist_last_t is None:
            self.rf_hist_last_t = self.programme["start_ms"]
        if t > self.rf_hist_last_t:
            days = (t - self.rf_hist_last_t) / MS_PER_DAY
            self.rf_hist_factor *= (1.0 + self._cash_rate_at(self.rf_hist_last_t) / PCT / DAYS_PER_YEAR) ** days
            self.rf_hist_last_t = t
        return self.programme["start_capital_aud"] * (self.rf_hist_factor - 1.0)

    def _sample(self, i: int, t: int) -> None:
        p = self.portfolio
        spot, mark, _ = self._value_now(i)
        if spot is None or mark is None:
            return
        v = p.value(spot, mark)
        fx = self.fx.rate_for(t)
        self._accrue_aud(t)
        self._accrue_fx(t, v.equity_usdt)
        unwound = self._unwound_aud(i, t, v.equity_usdt)
        days = (t - self.programme["start_ms"]) / MS_PER_DAY
        rf = risk_free_accrual(self.programme["start_capital_aud"], self.cfg.benchmark.risk_free_rate_aud_pct, days)
        m = margin_state(p.fut_wallet, p.perp_qty, p.perp_entry, mark, p.spot_btc, self.cfg.margin, self.tiers) if p.perp_qty else None
        self.db.add_equity({
            "ts_ms": t, "equity_usdt": v.equity_usdt, "equity_aud": v.equity_usdt * fx + self.aud_cash, "fx_mid": fx,
            "strategy_pnl_aud": (v.equity_usdt - p.initial_usdt) * fx,
            "net_pnl_aud": v.equity_usdt * fx + self.aud_cash - self.programme["start_capital_aud"],
            "net_pnl_aud_unwound": unwound - self.programme["start_capital_aud"], "funding_usdt": v.funding_usdt, "costs_usdt": v.costs_usdt,
            "basis_pnl_usdt": v.basis_pnl_usdt, "delta_pnl_usdt": v.delta_pnl_usdt, "margin_ratio": m.margin_ratio if m else 0.0,
            "net_delta_pct": v.net_delta_pct, "in_position": self.holding, "risk_free_aud": rf,
            "risk_free_hist_aud": self._rf_hist(t), "aud_cash": self.aud_cash, "fx_pnl_aud": self.fx_pnl_aud,
        })

    def _time_in_market(self) -> tuple[int, int]:
        held = self.db.scalar("SELECT COUNT(*) FROM funding_events WHERE perp_qty != 0") or 0
        total = self.db.scalar("SELECT COUNT(*) FROM funding_events") or 0
        return held, total

    def _summary(self) -> dict[str, Any]:
        db, p = self.db, self.portfolio
        last = db.query("SELECT * FROM equity ORDER BY ts_ms DESC LIMIT 1")[0]
        first_t = self.programme["start_ms"]
        days = (last["ts_ms"] - first_t) / MS_PER_DAY
        decisions = {r["action"]: r["n"] for r in db.query("SELECT action, COUNT(*) n FROM decisions GROUP BY action")}
        held, total = self._time_in_market()
        rts = db.query("SELECT exit_reason FROM round_trips WHERE status='closed'")
        exits: dict[str, int] = {}
        for r in rts:
            key = (r["exit_reason"] or "").split(":")[0].split(" (")[0][:60]
            exits[key] = exits.get(key, 0) + 1
        start_aud = self.programme["start_capital_aud"]
        net_unwound = last["net_pnl_aud_unwound"]
        rf = last["risk_free_aud"]
        years = days / DAYS_PER_YEAR if days > 0 else float("nan")
        ann = ((start_aud + net_unwound) / start_aud) ** (1 / years) - 1 if years and years > 0 and start_aud + net_unwound > 0 else float("nan")
        eq = db.query("SELECT net_pnl_aud_unwound, strategy_pnl_aud FROM equity ORDER BY ts_ms")
        peak, mdd = -math.inf, 0.0
        for r in eq:
            peak = max(peak, r["strategy_pnl_aud"])
            mdd = max(mdd, peak - r["strategy_pnl_aud"])
        fx_pnl = self.fx_pnl_aud
        return {
            "name": self.name,
            "module": self.module,
            "symbol": self.sym,
            "start": first_t,
            "end": last["ts_ms"],
            "days": days,
            "funding_intervals": total,
            "intervals_in_position": held,
            "time_in_market_pct": held / total * PCT if total else 0.0,
            "decisions": decisions,
            "round_trips": len(rts),
            "exit_reasons": exits,
            "initial_usdt": p.initial_usdt,
            "final_equity_usdt": last["equity_usdt"],
            "strategy_pnl_usdt": last["equity_usdt"] - p.initial_usdt,
            "funding_usdt": p.cum_funding,
            "fees_usdt": p.cum_fees_spot + p.cum_fees_perp,
            "slippage_usdt": p.cum_spread_impact + p.cum_latency,
            "leg_risk_usdt": p.cum_leg_risk,
            "basis_pnl_usdt": last["basis_pnl_usdt"],
            "start_capital_aud": start_aud,
            "onramp_cost_aud": self.programme["onramp_cost_aud"],
            "conversion_costs_aud": self.conv_cost_aud,
            "aud_interest_aud": self.aud_interest,
            "net_pnl_aud_unwound": net_unwound,
            "risk_free_aud": rf,
            "excess_vs_cash_aud": net_unwound - rf,
            "annualised_return_aud_pct": ann * PCT if math.isfinite(ann) else float("nan"),
            "risk_free_rate_pct": self.cfg.benchmark.risk_free_rate_aud_pct,
            "max_drawdown_strategy_aud": mdd,
            "fx_start": self.programme["start_fx_mid"],
            "fx_end": last["fx_mid"],
            "fx_translation_aud": fx_pnl,
            "excess_vs_cash_ex_fx_aud": net_unwound - fx_pnl - rf,
            "risk_free_hist_aud": last["risk_free_hist_aud"],
            "excess_vs_hist_cash_aud": net_unwound - last["risk_free_hist_aud"],
            "excess_vs_hist_cash_ex_fx_aud": net_unwound - fx_pnl - last["risk_free_hist_aud"],
            "open_at_end": self.holding,
            **{f"count_{k}": v for k, v in self.counters.items()},
        }
