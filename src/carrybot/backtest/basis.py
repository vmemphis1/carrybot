"""Idea 1 backtest: quarterly cash-and-carry, reusing the carry engine's
execution, ledger, margin, kill switches, AUD/FX accounting and reporting.

Differences from the funding-carry segment:
- the futures leg is a dated contract (its own klines/mark), not the perpetual;
- no funding; the return is the entry basis, realised by delivery;
- decisions every `basis.decision_interval_hours` while flat;
- at delivery the future settles at the average spot of the last
  `delivery_price_window_minutes` (index proxy), less a settlement fee at the
  futures taker rate (Binance's rule), then
  the spot is either kept for a roll into the next contract or sold;
- the basis kill switch watches widening versus the ENTRY basis (a quarterly
  future legitimately trades at a large premium to spot), with its own limit
  (`basis.max_basis_widening_pct`), and the drawdown kill switch measures the
  value locked in at delivery (mark-to-market widening converges back).
"""

from __future__ import annotations

import math

from carrybot.backtest.data import ContractSeries, HistoricalData
from carrybot.backtest.engine import BacktestSegment, SegmentResult
from carrybot.backtest.fx_history import FxSeries
from carrybot.config import PCT, Config
from carrybot.costs.model import round_down, spot_buy_qty_for, spot_net_received, target_perp_qty
from carrybot.models import LegFill, Market, OrderIntent, Side, TradeResult
from carrybot.sim.risk import reset_kill
from carrybot.strategy.basis import BasisOption, choose
from carrybot.timeutil import MS_PER_DAY, MS_PER_H, MS_PER_MIN

ROLL_REASON = "roll at delivery"


class BasisSegment(BacktestSegment):
    module = "basis"

    def __init__(self, cfg: Config, data: HistoricalData, fx: FxSeries, start_idx: int, end_idx: int, name: str,
                 contracts: list[ContractSeries]):
        super().__init__(cfg, data, None, fx, start_idx, end_idx, name)
        self.contracts = sorted(contracts, key=lambda c: c.expiry_ms)
        self.cur: ContractSeries | None = None
        self.entry_basis_pct: float | None = None
        self.every_ms = int(cfg.basis.decision_interval_hours * MS_PER_H)
        self.half_spread[Market.PERP] = cfg.basis.assumed_half_spread_bps_future  # the dated contract's (thinner) book
        # The spot-perp divergence limit is meaningless for a dated contract, whose
        # premium legitimately moves by several points before converging at delivery.
        kill_update: dict[str, float] = {"max_abs_basis_pct": cfg.basis.max_basis_widening_pct}
        if not cfg.basis.flatten_on_stale_data:
            kill_update["max_stale_minutes"] = math.inf  # pause while blind; margin is re-checked when data returns
        self.kill_cfg = cfg.kill_switch.model_copy(update=kill_update)
        self.counters.update({"deliveries": 0, "rolls": 0, "contract_price_from_mark_minutes": 0})
        self.holding_samples = 0
        self.samples = 0

    # ---- accessors: the futures leg is the current dated contract ---------------------------
    def _fut(self, which: str, i: int, c: ContractSeries | None = None) -> float | None:
        """Contract price. A minute with no trades in the (thinly traded) quarterly uses its
        mark price as the open/close reference: a live bot would see the order book, so a
        quiet contract is not stale data. Highs/lows (maker-fill checks) need real trades."""
        c = c or self.cur
        if c is None:
            return None
        v = c.get({"o": c.o, "h": c.h, "l": c.lo, "c": c.c}[which], i)
        if v is None and which in ("o", "c"):
            v = c.get(c.mark_c, i)
            if v is not None:
                self.counters["contract_price_from_mark_minutes"] += 1
        return v

    def _mark(self, i: int, which: str) -> float | None:
        c = self.cur
        if c is None:
            return self._px(self.data.spot_c, i)  # no futures position: only spot is valued
        v = c.get(c.mark_h if which == "h" else c.mark_c, i)
        if v is not None:
            return v
        alt = self._fut("o" if which == "o" else "c", i)
        if alt is not None:
            self.counters["mark_proxied_minutes"] += 1
        return alt

    def _fut_symbol(self) -> str:
        return self.cur.contract if self.cur else self.sym

    def _risk_basis_pct(self, i: int, spot: float, fut: float) -> float:
        """Adverse move only: the basis WIDENING beyond its entry level (a loss on the
        short future). Convergence towards spot is the profit being earned, not a risk."""
        return max(0.0, (fut / spot - 1.0) * PCT - (self.entry_basis_pct or 0.0))

    def _risk_predicted(self, i: int) -> float | None:
        return None

    def _dd_locked_adjustment(self, spot: float, mark: float) -> float:
        """Drawdown is measured on the value locked in at delivery: a short dated future
        that has widened shows a mark-to-market loss of qty x (future - spot) that
        converges back by delivery, so it is added back. Real losses (costs, early
        exits, deleverages) still count."""
        p = self.portfolio
        return abs(p.perp_qty) * (mark - spot) if p.perp_qty < 0 and self.cur is not None else 0.0

    def _update_last_px(self, i: int) -> None:
        s = self._px(self.data.spot_c, i - 1)
        if s is not None:
            self.last_px["spot"] = s
        f = self._fut("c", i - 1)
        if f is not None:
            self.last_px["perp"] = f
            self.last_px["mark"] = self._mark(i - 1, "c") or f

    # ---- main loop ------------------------------------------------------------------------------
    def run(self) -> SegmentResult:
        d, cfg = self.data, self.cfg
        start_t = d.time(self.start_idx)
        self._start_programme(start_t)
        sample_every = cfg.backtest.equity_sample_minutes
        next_sample = self.start_idx
        i = self.start_idx
        with self.db.tx():
            while i < self.end_idx:
                t = d.time(i)
                self._update_last_px(i)
                if self.cur is not None and t >= self.cur.expiry_ms:
                    self._deliver(i, t)
                self._bar_open(i, t, None)
                if t % self.every_ms == 0 and not self.holding and not self.pending_entry and not self.rs.flatten_pending:
                    self._decide_basis(i, t)
                if self.holding:
                    self._risk(i, t)
                if i >= next_sample:
                    self._sample(i, t)
                    next_sample = i + sample_every
                if self._busy():
                    i += 1
                    continue
                nxt_t = (t // self.every_ms + 1) * self.every_ms
                nxt = min(max(d.idx(nxt_t), i + 1), self.end_idx)
                while next_sample < nxt:
                    self._sample(next_sample, d.time(next_sample))
                    next_sample += sample_every
                i = nxt
            self._sample(self.end_idx - 1, d.time(self.end_idx - 1))
        return SegmentResult(self.name, start_t, d.time(self.end_idx), self.db, self._summary(), self.events.events)

    def _busy(self) -> bool:
        return super()._busy() or self.cur is not None

    # ---- options & decisions ------------------------------------------------------------------------
    def _options(self, i: int, t: int, spot_held_qty: float = 0.0) -> list[BasisOption]:
        d, p, cfg = self.data, self.portfolio, self.cfg
        spot = self._px(d.spot_c, i - 1)
        if spot is None:
            return []
        equity = p.value(spot, spot).equity_usdt if not p.perp_qty else p.spot_usdt + p.spot_btc * spot + p.fut_wallet
        capital = self._deployable_usdt(t, equity)
        out = []
        for c in self.contracts:
            if c.expiry_ms <= t:
                continue
            fut = self._fut("c", i - 1, c)
            if fut is None:
                continue
            days = (c.expiry_ms - t) / MS_PER_DAY
            spot_snap, fut_snap = self._snap(Market.SPOT, spot, t), self._snap(Market.PERP, fut, t)
            if spot_held_qty > 0:
                qty = round_down(spot_held_qty, self.rules.perp_qty_step)
                if qty <= 0:
                    continue
                entry_cost = self.cost_model.estimate_leg(fut_snap, Side.SELL, qty).total_usdt
                spot_qty_after = spot_held_qty
            else:
                qty = target_perp_qty(capital, fut, cfg.position, cfg.fees, self.rules)
                if qty <= 0:
                    continue
                est, spot_buy = self.cost_model.entry_estimate(spot_snap, fut_snap, qty, self.rules)
                entry_cost = est.total_usdt
                spot_qty_after = spot_net_received(spot_buy, cfg.fees)
            delivery_fee = qty * fut * cfg.fees.perp_taker_fee_pct / PCT
            spot_sale = self.cost_model.estimate_leg(spot_snap, Side.SELL, round_down(spot_qty_after, self.rules.spot_qty_step)).total_usdt
            conv = 0.0
            if self.aud_mode and self.aud_cash > 0 and spot_held_qty <= 0:
                conv = sum(self._conversion_costs_usdt(t, capital))
            out.append(BasisOption(c.contract, c.expiry_ms, days, spot, fut, qty, qty * (fut - spot),
                                   entry_cost + delivery_fee + spot_sale + conv, capital))
        return out

    def _contract(self, name: str) -> ContractSeries:
        return next(c for c in self.contracts if c.contract == name)

    def _decide_basis(self, i: int, t: int) -> None:
        cfg = self.cfg
        if self.rs.halted:
            self.cooldown_seen += 1
            if self.cooldown_seen >= cfg.backtest.kill_cooldown_intervals:
                self.events.emit("kill_reset", "backtest cooldown elapsed: kill switch reset", ts_ms=t)
                reset_kill(self.rs)
                self.cooldown_seen = 0
            return
        opts = self._options(i, t)
        if not opts and self._px(self.data.spot_c, i - 1) is None:
            self.counters["missed_decisions"] += 1
            return
        cash = self._cash_rate_at(t)
        best, reason = choose(opts, cash, cfg.basis)
        did = self._id()
        self.db.add_decision(did, t, t, "enter" if best else "stay_flat", reason,
                             {"cash_rate_pct": cash, "options": [(o.contract, round(o.annual_yield_pct, 3)) for o in opts]})
        if best is None:
            return
        if self.aud_mode and self.aud_cash > 0:
            self._fund_from_aud(i, t)
            delay = int(cfg.programme.idle_aud_transfer_delay_minutes * MS_PER_MIN)
            if delay > 0:
                self.pending_entry = {"execute_at_ms": t + delay, "decision_id": did, "contract": best.contract}
                return
        self._enter_basis(i, t, best, did)

    def _enter_pending(self, i: int, t: int) -> None:
        pe = self.pending_entry
        opts = [o for o in self._options(i, t) if o.contract == pe["contract"]]
        if not opts and self._px(self.data.spot_c, i - 1) is None:
            return  # wait for data
        self.pending_entry = None
        if not opts or opts[0].qty <= 0:
            self._return_to_aud(i, t)
            return
        self._enter_basis(i, t, opts[0], pe["decision_id"])

    def _enter_basis(self, i: int, t: int, opt: BasisOption, did: str) -> None:
        p, cfg = self.portfolio, self.cfg
        self.cur = self._contract(opt.contract)
        spot_buy = spot_buy_qty_for(opt.qty, cfg.fees, self.rules.spot_qty_step)
        equity = p.spot_usdt + p.fut_wallet
        deployable = equity * (1.0 - cfg.position.cash_reserve_pct / PCT)
        spot_cost = spot_buy * opt.spot * (1.0 + cfg.fees.spot_fee_rate)
        fut_target = max(deployable - spot_cost, opt.qty * opt.future / cfg.position.leverage * (1.0 + cfg.fees.perp_fee_rate))
        if fut_target > p.fut_wallet:
            p.transfer_spot_to_futures(fut_target - p.fut_wallet + cfg.margin.transfer_fee_usdt, cfg.margin.transfer_fee_usdt)
        rid = self._id()
        trade = self._execute([OrderIntent(Market.SPOT, Side.BUY, spot_buy), OrderIntent(Market.PERP, Side.SELL, opt.qty)],
                              "entry", f"basis entry {opt.contract}", t, Market(cfg.execution.entry_first_leg), i, did, rid)
        if trade is None:
            self.cur = None
            return
        self._open_round_trip(rid, t, did, opt, trade, equity_before=equity)

    def _open_round_trip(self, rid: str, t: int, did: str, opt: BasisOption, trade: TradeResult, equity_before: float) -> None:
        fut_leg = next(lg for lg in trade.legs if lg.market is Market.PERP)
        spot_px = next((lg.vwap for lg in trade.legs if lg.market is Market.SPOT), opt.spot)
        self.entry_basis_pct = (fut_leg.vwap / spot_px - 1.0) * PCT
        self.ss.round_trip_id = rid
        self.db.upsert("round_trips", {
            "round_trip_id": rid, "entry_ts_ms": t, "entry_decision_id": did, "notional_usdt": opt.qty * opt.spot,
            "pred_net_horizon_usdt": opt.net_usdt, "pred_funding_per_interval_usdt": None, "pred_round_trip_cost_usdt": opt.cost_usdt,
            "status": "open", "data": {"equity_before_usdt": equity_before, "contract": opt.contract, "days": opt.days_to_expiry,
                                       "annual_yield_pct": opt.annual_yield_pct, "basis_pct": opt.basis_pct},
        }, "round_trip_id")

    # ---- delivery & exits ---------------------------------------------------------------------------
    def _deliver(self, i: int, t: int) -> None:
        d, p, cfg, c = self.data, self.portfolio, self.cfg, self.cur
        e = d.idx(c.expiry_ms)
        window = [self._px(d.spot_c, j) for j in range(e - cfg.basis.delivery_price_window_minutes, e)]
        window = [x for x in window if x is not None]
        price = sum(window) / len(window) if window else self.last_px.get("spot")
        if p.perp_qty:
            qty = abs(p.perp_qty)
            fee = qty * price * cfg.fees.perp_taker_fee_pct / PCT  # settlement fee = taker rate
            tid = self._id()
            f = LegFill(self._id(), tid, Market.PERP, Side.BUY if p.perp_qty < 0 else Side.SELL, qty, price, c.expiry_ms, c.expiry_ms,
                        price, price, price, "USDT", fee, fee, fee, 0.0, 0.0, 0.0, 0, False, False, 0,
                        f"delivery:{c.contract}", f"delivery:{c.contract}", 0)
            trade = TradeResult(tid, "delivery", f"{c.contract} delivered at {price:.2f}", c.expiry_ms, c.expiry_ms, [f])
            p.mark_delta(price)
            p.apply_fill(f)
            self.db.add_trade(trade, None, self.ss.round_trip_id)
        self.counters["deliveries"] += 1
        self.cur = None
        self.entry_basis_pct = None
        rid = self.ss.round_trip_id
        if rid:
            spot = self._px(d.spot_o, i) or self.last_px.get("spot")
            self.tracker.close_round_trip(round_trip_id=rid, exit_ts_ms=t, equity_after_usdt=p.value(spot, spot).equity_usdt,
                                          exit_reason=f"delivery {c.contract}")
            self.ss.round_trip_id = None
        if cfg.basis.roll_at_delivery and not self.rs.halted and p.spot_btc > 0:
            opts = self._options(i + 1, t, spot_held_qty=p.spot_btc)
            best, reason = choose(opts, self._cash_rate_at(t), cfg.basis)
            if best is not None:
                self.cur = self._contract(best.contract)
                rid = self._id()
                equity = p.value(best.spot, best.spot).equity_usdt
                fut_target = best.qty * best.future / cfg.position.leverage * (1.0 + cfg.fees.perp_fee_rate)
                if fut_target > p.fut_wallet:
                    p.transfer_spot_to_futures(fut_target - p.fut_wallet, cfg.margin.transfer_fee_usdt)
                trade = self._execute_taker([OrderIntent(Market.PERP, Side.SELL, best.qty)], "entry", f"{ROLL_REASON} into {best.contract}",
                                            t, Market.PERP, i, None, rid)
                if trade is not None:
                    self.counters["rolls"] += 1
                    self._open_round_trip(rid, t, rid, best, trade, equity_before=equity)
                    return
                self.cur = None
        self._sell_spot(i, t, "no contract clears the hurdle at delivery" if not self.rs.halted else "kill switch")

    def _sell_spot(self, i: int, t: int, reason: str) -> None:
        p = self.portfolio
        sq = round_down(p.spot_btc, self.rules.spot_qty_step)
        if sq > 0 and sq * (self.last_px.get("spot") or 0) >= self.rules.spot_min_notional:
            self._execute_taker([OrderIntent(Market.SPOT, Side.SELL, sq)], "exit", reason, t, Market.SPOT, i, None, None)
        if p.fut_wallet > self.cfg.margin.transfer_fee_usdt:
            p.transfer_futures_to_spot(p.fut_wallet, self.cfg.margin.transfer_fee_usdt)
        if self.aud_mode:
            self._return_to_aud(i, t)

    def _after_exit(self, i: int, t: int, reason: str) -> None:
        super()._after_exit(i, t, reason)
        self.cur = None
        self.entry_basis_pct = None

    def _maybe_rebalance(self, i: int, interval_t: int) -> None:
        if self.cur is not None:
            super()._maybe_rebalance(i, interval_t)

    # ---- summary ---------------------------------------------------------------------------------
    def _sample(self, i: int, t: int) -> None:
        super()._sample(i, t)
        self.samples += 1
        self.holding_samples += 1 if self.holding else 0

    def _time_in_market(self) -> tuple[int, int]:
        return self.holding_samples, self.samples
