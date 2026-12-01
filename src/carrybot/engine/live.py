"""Live paper-trading engine: public market data in, simulated fills out.

One asyncio loop drives everything. Feed runners keep the books, mark price,
FX and server clock fresh in their own tasks; `tick()` then, in order:
  1. books funding timestamps that have passed (position at T from the fill log)
  2. starts settlement fetches for ACTUAL settled rates (never books predictions)
  3. evaluates kill switches / margin (top-up, deleverage, liquidation)
  4. refuses to decide anything if the stale-data guard fails
  5. runs a deferred exit, the per-interval decision, and rebalance checks
  6. samples equity, writes the status snapshot and the daily report
Every state change is persisted to SQLite in the same transaction as the event
that caused it, so a restart resumes the same simulated position.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from carrybot.adapters.base import ExchangeAdapter
from carrybot.config import PCT, Config
from carrybot.costs.fx import aud_to_usdt, usdt_to_aud
from carrybot.costs.model import CostModel, round_down, round_up, target_perp_qty
from carrybot.events import EventSink, JsonlWriter, RateLimiter
from carrybot.market.state import FreshnessReport, MarketView, check_freshness
from carrybot.models import BookSnapshot, FeedHealth, InstrumentRules, LegFill, Market, OrderIntent, Side, TradeResult
from carrybot.reliability.tracker import ReliabilityTracker
from carrybot.sim.execution import PaperExecutor, new_id
from carrybot.sim.funding import funding_payment, match_settlement
from carrybot.sim.ledger import Portfolio, Valuation, aud_view, risk_free_accrual
from carrybot.sim.margin import MarginState, build_tiers, deleverage_qty, margin_state, required_topup
from carrybot.sim.risk import RiskInputs, RiskState, evaluate_risk, fire_kill
from carrybot.storage.db import Database
from carrybot.strategy.carry import Action, Decision, DecisionInputs, StrategyState, advance_state, decide, estimate_rates
from carrybot.strategy.rebalance import rebalance_intent
from carrybot.timeutil import MS_PER_DAY, MS_PER_MIN, MS_PER_S, ServerClock, local_ms

log = logging.getLogger("carrybot.engine")

SETTLEMENT_MATCH_TOLERANCE_MS = MS_PER_MIN  # exchange funding stamps carry ms jitter


class FeedBookSource:
    """BookSource for the executor, backed by the live book feeds."""

    def __init__(self, feeds: dict[Market, Any], clock: ServerClock, now_local: Callable[[], int]):
        self.feeds = feeds
        self.clock = clock
        self.now_local = now_local

    def snapshot(self, market: Market) -> BookSnapshot:
        now = self.now_local()
        return self.feeds[market].book.snapshot(now, self.clock.to_server(now))

    def book_age_ms(self, market: Market) -> int:
        h: FeedHealth = self.feeds[market].health
        if h.last_update_local_ms is None:
            return 2**31
        return self.now_local() - h.last_update_local_ms


@dataclasses.dataclass
class EngineState:
    last_funding_time_ms: int | None = None
    last_daily_report_date: str | None = None

    @classmethod
    def from_dict(cls, d: dict | None) -> "EngineState":
        return cls(**d) if d else cls()


class LiveEngine:
    def __init__(
        self,
        cfg: Config,
        *,
        adapter: ExchangeAdapter,
        db: Database,
        events: EventSink,
        spot_feed: Any,
        perp_feed: Any,
        mark_feed: Any,
        fx_feed: Any,
        clock: ServerClock,
        background_tasks: list[Any] | None = None,
        now_local: Callable[[], int] = local_ms,
        sleep: Callable[[float], Any] = asyncio.sleep,
        id_factory: Callable[[], str] = new_id,
        log_dir: str | None = None,
    ):
        self.cfg = cfg
        self.adapter = adapter
        self.db = db
        self.events = events
        self.spot_feed = spot_feed
        self.perp_feed = perp_feed
        self.mark_feed = mark_feed
        self.fx_feed = fx_feed
        self.clock = clock
        self.background = background_tasks or []
        self.now_local = now_local
        self.sleep = sleep
        self.id_factory = id_factory
        self.books = FeedBookSource({Market.SPOT: spot_feed, Market.PERP: perp_feed}, clock, now_local)
        self.executor = PaperExecutor(self.books, clock.now_ms, cfg, sleep=sleep, id_factory=id_factory)
        self.cost_model = CostModel(cfg.fees, cfg.execution, cfg.strategy)
        self.tiers = build_tiers(cfg.margin.maintenance_tiers)
        self.tracker = ReliabilityTracker(db, cfg)
        log_dir = log_dir if log_dir is not None else cfg.programme.log_dir
        self.fills_log = JsonlWriter(Path(log_dir) / "fills.jsonl")
        self.decisions_log = JsonlWriter(Path(log_dir) / "decisions.jsonl")
        self.trade_lock = asyncio.Lock()
        self.rules: InstrumentRules | None = None
        self.interval_ms: int = 0
        self.programme: dict[str, Any] | None = None
        self.portfolio: Portfolio | None = None
        self.strategy_state = StrategyState()
        self.risk_state = RiskState()
        self.engine_state = EngineState()
        self._stop = asyncio.Event()
        self._settle_task: asyncio.Task | None = None
        self._last = {"equity": 0, "status": 0, "console": 0, "rebalance": 0}
        self._stale_log = RateLimiter(cfg.feeds.stale_log_every_s)
        self._alert_log = RateLimiter(cfg.feeds.stale_log_every_s)
        self.last_status: dict[str, Any] | None = None

    # ==== lifecycle ==========================================================================
    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        tasks = [asyncio.create_task(t) for t in self.background]
        try:
            await self.startup()
            while not self._stop.is_set():
                try:
                    await self.tick()
                except Exception as exc:  # keep running; every failure is logged
                    log.exception("tick failed")
                    self.events.emit("engine_error", "tick failed", level="ERROR", error=repr(exc))
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.engine.tick_interval_ms / MS_PER_S)
        finally:
            self._persist()
            await self.drain()
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            self.events.emit("shutdown", "engine stopped; state persisted")

    async def startup(self) -> None:
        self.rules = await self._load_rules()
        self.interval_ms = self.rules.funding_interval_ms
        await self._load_funding_history()
        self.programme = self.db.get_kv("programme")
        pf = self.db.get_kv("portfolio")
        self.portfolio = Portfolio.from_dict(pf) if pf else None
        self.strategy_state = StrategyState.from_dict(self.db.get_kv("strategy_state"))
        self.risk_state = RiskState.from_dict(self.db.get_kv("risk_state"))
        self.engine_state = EngineState.from_dict(self.db.get_kv("engine_state"))
        resumed = self.portfolio is not None
        self.events.emit(
            "startup",
            "resumed existing programme" if resumed else "no programme yet: will initialise when FX is live",
            mode="PAPER (simulation only)",
            config_hash=self.cfg.full_hash(),
            params_hash=self.cfg.strategy_params_hash(),
            rules=dataclasses.asdict(self.rules),
            in_position=self.holding,
            halted=self.risk_state.halted,
        )
        if resumed and self.engine_state.last_funding_time_ms is not None:
            self.events.emit("resume", "funding timestamps missed while down will be settled from the exchange's published rates",
                             last_funding_time_ms=self.engine_state.last_funding_time_ms)

    async def _load_rules(self) -> InstrumentRules:
        try:
            rules = await self.adapter.fetch_instrument_rules()
            self.events.emit("instrument_rules", "fetched from public exchangeInfo", **dataclasses.asdict(rules))
            return rules
        except Exception as exc:
            rules = self.adapter.fallback_rules()  # type: ignore[attr-defined]
            self.events.emit("instrument_rules", "exchangeInfo unavailable: using config fallback", level="WARNING", error=repr(exc), **dataclasses.asdict(rules))
            return rules

    async def _load_funding_history(self) -> None:
        try:
            recs = await self.adapter.fetch_funding_history(None, None, self.cfg.funding.history_load_n)
            with self.db.tx():
                self.db.add_settled_rates(recs)
            self.events.emit("funding_history", f"loaded {len(recs)} settled rates")
        except Exception as exc:
            self.events.emit("funding_history", "could not load settled-rate history", level="WARNING", error=repr(exc))

    async def drain(self) -> None:
        if self._settle_task is not None:
            with contextlib.suppress(Exception):
                await self._settle_task

    def _persist(self) -> None:
        now = self.now_local()
        with self.db.tx():
            if self.portfolio is not None:
                self.db.set_kv("portfolio", self.portfolio.to_dict(), now)
            self.db.set_kv("strategy_state", self.strategy_state.to_dict(), now)
            self.db.set_kv("risk_state", self.risk_state.to_dict(), now)
            self.db.set_kv("engine_state", dataclasses.asdict(self.engine_state), now)

    # ==== tick =================================================================================
    async def tick(self) -> None:
        now_local = self.now_local()
        now = self.clock.to_server(now_local)
        fr = check_freshness(
            [self.spot_feed.health, self.perp_feed.health, self.mark_feed.health],
            self.fx_feed.health,
            self.clock,
            now_local,
            self.cfg.feeds,
            self.cfg.fx,
            self.cfg.clock,
        )
        if self.programme is None:
            if fr.fx_ok and self.fx_feed.latest is not None:
                self._init_programme(now)
            else:
                if self._stale_log.allow("init", now):
                    self.events.emit("waiting", "waiting for a live AUD/USDT quote to start the programme", reasons=fr.reasons)
                return
        view = self._view(now)
        self._process_funding_crossings(now)
        self._maybe_start_settlements(now)
        await self._risk_step(now, fr, view)
        if not fr.ok or view is None:
            if self._stale_log.allow("stale", now):
                self.events.emit("stale_data", "stale-data guard: no decisions this tick", level="WARNING", reasons=fr.reasons, ages_s=fr.ages_s)
            self._periodic(now, view, fr)
            return
        await self._maybe_deferred_exit(now, view)
        await self._maybe_decide(now, view, fr)
        await self._maybe_rebalance(now, view)
        self._periodic(now, view, fr)

    @property
    def holding(self) -> bool:
        p = self.portfolio
        if p is None:
            return False
        step = self.rules.spot_qty_step if self.rules else 0.0
        return p.is_open(step)

    # ==== market view ============================================================================
    def _view(self, now: int) -> MarketView | None:
        sb, pb, mk = self.spot_feed.book, self.perp_feed.book, self.mark_feed.latest
        if mk is None or sb.best_bid() is None or sb.best_ask() is None or pb.best_bid() is None or pb.best_ask() is None:
            return None
        return MarketView(
            spot_mid=sb.mid(),
            spot_bid=sb.best_bid(),
            spot_ask=sb.best_ask(),
            perp_mid=pb.mid(),
            perp_bid=pb.best_bid(),
            perp_ask=pb.best_ask(),
            mark=mk,
            fx=self.fx_feed.latest,
            server_now_ms=now,
        )

    # ==== programme ==============================================================================
    def _init_programme(self, now: int) -> None:
        fx = self.fx_feed.latest
        conv = aud_to_usdt(self.cfg.programme.starting_capital_aud, fx, self.cfg.fx)
        self.portfolio = Portfolio(initial_usdt=conv.amount_out, spot_usdt=conv.amount_out)
        self.programme = {
            "start_ms": now,
            "start_capital_aud": self.cfg.programme.starting_capital_aud,
            "initial_usdt": conv.amount_out,
            "start_fx_bid": fx.bid,
            "start_fx_ask": fx.ask,
            "start_fx_mid": fx.mid,
            "fx_providers": list(fx.providers),
            "onramp_cost_aud": conv.cost_aud,
            "config_hash": self.cfg.full_hash(),
            "params_hash": self.cfg.strategy_params_hash(),
            "venue": self.adapter.venue,
            "mode": "paper",
        }
        with self.db.tx():
            self.db.set_kv("programme", self.programme, now)
            self.db.set_kv("portfolio", self.portfolio.to_dict(), now)
        self.events.emit(
            "programme_start",
            f"converted {self.cfg.programme.starting_capital_aud:.2f} AUD -> {conv.amount_out:.2f} USDT (simulated on-ramp)",
            fx_mid=fx.mid,
            rate_paid=conv.rate_used,
            onramp_cost_aud=conv.cost_aud,
        )

    # ==== funding ================================================================================
    def _process_funding_crossings(self, now: int) -> None:
        es = self.engine_state
        mk = self.mark_feed.latest
        if es.last_funding_time_ms is None:
            if mk is None:
                return
            es.last_funding_time_ms = mk.next_funding_time_ms - self.interval_ms  # no backfill before the programme
            self.db.set_kv("engine_state", dataclasses.asdict(es))
            return
        t = es.last_funding_time_ms + self.interval_ms
        while t <= now:
            qty = self.db.perp_qty_at(t)
            observed = mk.mark_price if (mk is not None and abs(now - t) <= self.cfg.feeds.max_staleness_s * MS_PER_S) else None
            with self.db.tx():
                self.db.upsert(
                    "funding_events",
                    {"funding_time_ms": t, "perp_qty": qty, "status": "pending", "mark_price": observed, "created_ms": now, "attempts": 0},
                    "funding_time_ms",
                )
                es.last_funding_time_ms = t
                self.db.set_kv("engine_state", dataclasses.asdict(es))
            self.events.emit("funding_time", "funding timestamp passed", funding_time_ms=t, perp_qty=qty, settles_with="published settled rate")
            t += self.interval_ms

    def _maybe_start_settlements(self, now: int) -> None:
        if self._settle_task is not None and not self._settle_task.done():
            return
        f = self.cfg.funding
        due = [
            e
            for e in self.db.pending_funding_events()
            if now >= e["funding_time_ms"] + f.settlement_fetch_delay_s * MS_PER_S
            and (e["last_attempt_ms"] is None or now - e["last_attempt_ms"] >= f.settlement_retry_s * MS_PER_S)
        ]
        if due:
            self._settle_task = asyncio.create_task(self._settle(due, now))

    async def _settle(self, due: list[dict[str, Any]], now: int) -> None:
        start = min(e["funding_time_ms"] for e in due) - self.interval_ms
        end = max(e["funding_time_ms"] for e in due) + self.interval_ms
        try:
            records = await self.adapter.fetch_funding_history(start, end, limit=len(due) + 4)
        except Exception as exc:
            self.events.emit("settlement_error", "settled-rate fetch failed (will retry)", level="WARNING", error=repr(exc))
            records = []
        if records:
            with self.db.tx():
                self.db.add_settled_rates(records)
        for e in due:
            t = e["funding_time_ms"]
            rec = match_settlement(records, t, SETTLEMENT_MATCH_TOLERANCE_MS)
            if rec is None:
                late = (now - t) >= self.cfg.funding.settlement_alert_after_minutes * MS_PER_MIN
                with self.db.tx():
                    self.db.conn.execute(
                        "UPDATE funding_events SET attempts=attempts+1, last_attempt_ms=?, alerted=? WHERE funding_time_ms=?",
                        (now, 1 if late else e["alerted"], t),
                    )
                if late and not e["alerted"]:
                    self.events.emit("settlement_missing", "settled rate still not published; nothing booked (predicted funding is never booked)", level="ERROR", funding_time_ms=t)
                continue
            mark, source = rec.mark_price, "exchange_settlement"
            if mark is None and e["mark_price"] is not None:
                mark, source = e["mark_price"], "observed_at_funding_time"
            if mark is None:
                try:
                    mark, source = await self.adapter.fetch_mark_price_at(t), "mark_price_kline"
                except Exception as exc:
                    self.events.emit("settlement_error", "mark price at funding time unavailable", level="WARNING", error=repr(exc))
                    continue
            qty = e["perp_qty"] or 0.0
            amount = funding_payment(qty, mark, rec.rate) if qty else 0.0
            with self.db.tx():
                if amount:
                    self.portfolio.apply_funding(amount)
                    self.db.set_kv("portfolio", self.portfolio.to_dict())
                self.db.upsert(
                    "funding_events",
                    {"funding_time_ms": t, "status": "settled", "rate": rec.rate, "mark_price": mark, "mark_source": source,
                     "amount_usdt": amount, "settled_ms": now},
                    "funding_time_ms",
                )
                self.tracker.on_settled_rate(t, rec.rate, amount if qty else None, self.interval_ms)
            pred = self.db.scalar("SELECT nowcast_rate FROM interval_predictions WHERE funding_time_ms=?", (t,))
            self.events.emit(
                "funding_settled",
                f"settled rate {rec.rate * PCT:.4f}% booked {amount:+.4f} USDT" if qty else f"settled rate {rec.rate * PCT:.4f}% (flat: nothing booked)",
                funding_time_ms=t, rate=rec.rate, predicted_at_decision=pred, perp_qty=qty, mark_price=mark, mark_source=source, amount_usdt=amount,
            )

    # ==== risk ====================================================================================
    def _margin(self, view: MarketView) -> MarginState:
        p = self.portfolio
        return margin_state(p.fut_wallet, p.perp_qty, p.perp_entry, view.mark.mark_price, p.spot_btc, self.cfg.margin, self.tiers)

    def _aud(self, val: Valuation, view: MarketView) -> Any:
        fx = self.fx_feed.latest
        p = self.portfolio
        exit_cost = 0.0
        if self.holding:
            try:
                exit_cost = self.cost_model.exit_estimate(
                    self.books.snapshot(Market.SPOT), self.books.snapshot(Market.PERP),
                    round_down(p.spot_btc, self.rules.spot_qty_step), abs(p.perp_qty),
                ).total_usdt
            except ValueError:
                exit_cost = 0.0
        unwound = usdt_to_aud(max(val.equity_usdt - exit_cost, 0.0), fx, self.cfg.fx).amount_out
        days = (view.server_now_ms - self.programme["start_ms"]) / MS_PER_DAY
        rf = risk_free_accrual(self.programme["start_capital_aud"], self.cfg.benchmark.risk_free_rate_aud_pct, days)
        return aud_view(
            equity_usdt=val.equity_usdt,
            initial_usdt=self.programme["initial_usdt"],
            start_capital_aud=self.programme["start_capital_aud"],
            start_fx_mid=self.programme["start_fx_mid"],
            fx_mid=fx.mid,
            unwound_aud=unwound,
            risk_free_aud=rf,
        )

    async def _risk_step(self, now: int, fr: FreshnessReport, view: MarketView | None) -> None:
        p = self.portfolio
        margin = val = None
        dd_metric = None
        if view is not None:
            val = p.value(view.spot_mid, view.mark.mark_price)
            margin = self._margin(view) if p.perp_qty else None
            if fr.fx_ok and self.fx_feed.latest is not None:
                fx_mid = self.fx_feed.latest.mid
                if self.cfg.kill_switch.drawdown_basis == "strategy":
                    dd_metric = (val.equity_usdt - self.programme["initial_usdt"]) * fx_mid
                else:
                    dd_metric = val.equity_usdt * fx_mid
        holding = self.holding
        inputs = RiskInputs(
            now_ms=now,
            fresh=fr.ok and view is not None,
            in_position=holding,
            margin=margin,
            basis_pct=view.basis_pct if view is not None else None,
            predicted_rate=view.mark.predicted_funding_rate if view is not None else None,
            drawdown_metric_aud=dd_metric,
        )
        actions = evaluate_risk(inputs, self.risk_state, self.cfg.kill_switch, self.cfg.margin)
        for a in actions:
            if a.kind == "kill" and not self.risk_state.halted:
                fire_kill(self.risk_state, a.reason, now, holding)
                self.events.emit("kill_switch", a.reason, level="ERROR", **a.data)
                self._persist()
            elif a.kind == "liquidate" and view is not None:
                await self._liquidate(now, view, a.reason)
            elif a.kind == "topup" and view is not None and margin is not None:
                await self._topup(now, view, margin)
            elif a.kind == "alert" and self._alert_log.allow("margin", now):
                self.events.emit("margin_alert", a.reason, level="WARNING", **a.data)
        if self.risk_state.flatten_pending:
            if not self.holding:
                self.risk_state.flatten_pending = False
                self._persist()
            elif fr.ok and view is not None:
                await self._execute_exit(kind="kill_exit", reason=f"kill switch: {self.risk_state.halt_reason}", decision_id=None,
                                         interval_t=view.mark.next_funding_time_ms)
                self.risk_state.flatten_pending = False
                self._persist()

    async def _topup(self, now: int, view: MarketView, m: MarginState) -> None:
        p = self.portfolio
        fee = self.cfg.margin.transfer_fee_usdt
        need = required_topup(m, p.perp_qty, p.perp_entry, view.mark.mark_price, p.spot_btc, self.cfg.margin, self.tiers)
        if need <= 0:
            return
        short = p.spot_usdt < need + fee
        moved = p.transfer_spot_to_futures(min(need + fee, max(p.spot_usdt, 0.0)), fee)
        if moved > 0:
            self.events.emit("forced_topup", f"moved {moved:.2f} USDT spot -> futures" + (" (spot reserve exhausted)" if short else ""),
                             level="WARNING", margin_ratio_pct=m.margin_ratio * PCT, liq_distance_pct=m.liq_distance_pct)
        if short:
            cost_rate = self.cfg.fees.spot_fee_rate + self.cfg.fees.perp_fee_rate
            d = deleverage_qty(p.fut_wallet, p.perp_qty, p.perp_entry, view.mark.mark_price, view.spot_mid, p.spot_btc, 0.0,
                               cost_rate, self.cfg.margin, self.tiers, self.rules.perp_qty_step,
                               self.rules.perp_min_notional / view.mark.mark_price)
            if d > 0:
                spot_qty = min(round_up(d, self.rules.spot_qty_step), round_down(p.spot_btc, self.rules.spot_qty_step))
                intents = [OrderIntent(Market.PERP, Side.BUY, d), OrderIntent(Market.SPOT, Side.SELL, spot_qty)]
                await self._execute(intents, kind="forced_deleverage", reason="margin top-up exceeded the spot reserve",
                                    interval_t=view.mark.next_funding_time_ms, first=Market.PERP, decision_id=None,
                                    round_trip_id=self.strategy_state.round_trip_id)
                extra = p.transfer_spot_to_futures(max(p.spot_usdt, 0.0), fee)
                self.events.emit("forced_deleverage", f"reduced both legs by {d} BTC and moved {extra:.2f} USDT to futures", level="WARNING")
        self._persist()

    async def _liquidate(self, now: int, view: MarketView, reason: str) -> None:
        p = self.portfolio
        if not p.perp_qty:
            return
        qty = abs(p.perp_qty)
        mark = view.mark.mark_price
        side = Side.BUY if p.perp_qty < 0 else Side.SELL
        fee = qty * mark * self.cfg.margin.liquidation_fee_pct / PCT
        trade_id = self.id_factory()
        f = LegFill(
            fill_id=self.id_factory(), trade_id=trade_id, market=Market.PERP, side=side, qty=qty, vwap=mark,
            decision_ts_ms=now, fill_ts_ms=now, decision_mid=mark, fill_mid=mark, predicted_vwap=mark,
            fee_asset="USDT", fee_amount=fee, fee_usdt=fee, predicted_fee_usdt=0.0, spread_impact_usdt=0.0,
            latency_usdt=0.0, predicted_slippage_usdt=0.0, levels_used=0, thin_book=False, stale_book=False,
            book_age_ms=0, snapshot_ref="liquidation@mark", decision_snapshot_ref="liquidation@mark", leg_index=0,
        )
        trade = TradeResult(trade_id, "liquidation", reason, now, view.mark.next_funding_time_ms, [f])
        with self.db.tx():
            p.mark_delta(view.spot_mid)
            absorbed = p.apply_liquidation_fill(f)
            self.db.add_trade(trade, None, self.strategy_state.round_trip_id)
            fire_kill(self.risk_state, "simulated exchange liquidation", now, self.holding)
            self._persist()
        self.events.emit("liquidation", "perp position liquidated at mark (simulated)", level="ERROR", mark=mark, fee_usdt=fee, insurance_absorbed_usdt=absorbed)

    # ==== decisions ================================================================================
    async def _maybe_deferred_exit(self, now: int, view: MarketView) -> None:
        pe = self.strategy_state.pending_exit
        if pe and now >= pe["execute_at_ms"]:
            await self._execute_exit(kind="exit", reason=pe["reason"] + " (deferred until after funding)", decision_id=pe["decision_id"], interval_t=pe["interval_t"])

    async def _maybe_decide(self, now: int, view: MarketView, fr: FreshnessReport) -> None:
        t = view.mark.next_funding_time_ms
        ss = self.strategy_state
        if ss.last_decision_funding_time_ms is not None and ss.last_decision_funding_time_ms >= t:
            return
        lead = self.cfg.strategy.decision_lead_s * MS_PER_S
        if now < t - lead or now >= t:
            return
        if ss.last_decision_funding_time_ms is not None and t - ss.last_decision_funding_time_ms > self.interval_ms:
            missed = (t - ss.last_decision_funding_time_ms) // self.interval_ms - 1
            self.events.emit("missed_decisions", f"{missed} decision point(s) missed (downtime or stale data)", level="WARNING")
        await self._decide(t, now, view, fr)

    async def _decide(self, t: int, now: int, view: MarketView, fr: FreshnessReport) -> None:
        p, ss, rules = self.portfolio, self.strategy_state, self.rules
        spot_snap, perp_snap = self.books.snapshot(Market.SPOT), self.books.snapshot(Market.PERP)
        trailing = [r["rate"] for r in self.db.recent_settled_rates(self.cfg.strategy.trailing_settled_n, before_ms=t)]
        val = p.value(view.spot_mid, view.mark.mark_price)
        mark = view.mark.mark_price
        rt = None
        holding = self.holding
        if holding:
            qty = abs(p.perp_qty)
            exit_est = self.cost_model.exit_estimate(spot_snap, perp_snap, round_down(p.spot_btc, rules.spot_qty_step), qty)
            rt = self.cost_model.round_trip(spot_snap, perp_snap, qty, rules)
            exit_cost = exit_est.total_usdt
        else:
            qty = target_perp_qty(val.equity_usdt, perp_snap.mid, self.cfg.position, self.cfg.fees, rules)
            if qty > 0:
                rt = self.cost_model.round_trip(spot_snap, perp_snap, qty, rules)
            exit_cost = rt.exit.total_usdt if rt else 0.0
        notional = qty * mark
        inputs = DecisionInputs(
            funding_time_ms=t,
            interval_ms=self.interval_ms,
            predicted_rate=view.mark.predicted_funding_rate,
            trailing_rates=trailing,
            in_position=holding,
            intervals_held=ss.intervals_held,
            intervals_since_exit=ss.intervals_since_exit,
            consecutive_negative_before=ss.consecutive_negative,
            notional_usdt=notional,
            round_trip_cost_usdt=rt.total_usdt if rt else 0.0,
            exit_cost_usdt=exit_cost,
            halted=self.risk_state.halted,
        )
        decision = decide(inputs, self.cfg.strategy)
        if decision.action is Action.ENTER and not fr.fx_ok:
            decision = dataclasses.replace(decision, action=Action.BLOCKED, reason="FX feed stale: no new entries")
        if decision.action is Action.ENTER and self.strategy_state.pending_exit:
            decision = dataclasses.replace(decision, action=Action.BLOCKED, reason="exit pending")
        decision_id = self.id_factory()
        planned = 0.0
        if decision.action is Action.ENTER and rt:
            planned = rt.entry.total_usdt
        elif decision.action is Action.EXIT:
            planned = exit_cost
        in_pos_after = (holding and decision.action is not Action.EXIT) or decision.action is Action.ENTER or (
            decision.action is Action.EXIT and decision.defer_exit
        )
        ref_notional = self.cfg.reliability.reference_notional_usdt or notional
        record = {
            "decision_id": decision_id,
            "ts_ms": now,
            "funding_time_ms": t,
            "decision": decision.to_dict(),
            "inputs": {k: v for k, v in dataclasses.asdict(inputs).items() if k != "trailing_rates"},
            "trailing_n": len(trailing),
            "spot_snapshot": spot_snap.reference(),
            "perp_snapshot": perp_snap.reference(),
            "round_trip": None if rt is None else {"total_usdt": rt.total_usdt, "total_bps": rt.total_bps,
                                                    "entry_usdt": rt.entry.total_usdt, "exit_usdt": rt.exit.total_usdt},
        }
        with self.db.tx():
            self.db.add_decision(decision_id, now, t, decision.action.value, decision.reason, record)
            self.tracker.finalize_intervals(t)
            self.tracker.record_decision(
                decision_id=decision_id, decision=decision, inputs=inputs, decision_ts_ms=now,
                in_position_after=in_pos_after, notional_usdt=notional if in_pos_after else ref_notional,
                planned_trade_cost_usdt=planned,
            )
            advance_state(ss, decision)
            ss.last_decision_funding_time_ms = t
            self._persist()
        self.decisions_log.write(record)
        self.events.emit("decision", f"{decision.action.value}: {decision.reason}", funding_time_ms=t,
                         predicted_rate=view.mark.predicted_funding_rate, expected_rate=decision.rates.conservative,
                         predicted_net_horizon_usdt=decision.predicted_net_horizon_usdt)
        if decision.action is Action.ENTER and rt is not None:
            await self._enter(t, now, decision, decision_id, inputs, qty, rt, val)
        elif decision.action is Action.EXIT:
            if decision.defer_exit:
                ss.pending_exit = {
                    "execute_at_ms": t + int(self.cfg.strategy.post_funding_exit_delay_s * MS_PER_S),
                    "reason": decision.reason,
                    "decision_id": decision_id,
                    "interval_t": t,
                }
                self._persist()
            else:
                await self._execute_exit(kind="exit", reason=decision.reason, decision_id=decision_id, interval_t=t)

    async def _enter(self, t: int, now: int, decision: Decision, decision_id: str, inputs: DecisionInputs, qty: float, rt: Any, val: Valuation) -> None:
        p = self.portfolio
        spot_cost = rt.spot_buy_qty * rt.entry.legs[0].vwap
        deployable = val.equity_usdt * (1.0 - self.cfg.position.cash_reserve_pct / PCT)
        fut_target = max(deployable - spot_cost, qty * rt.entry.legs[1].vwap / self.cfg.position.leverage * (1.0 + self.cfg.fees.perp_fee_rate))
        if fut_target > p.fut_wallet:
            p.transfer_spot_to_futures(fut_target - p.fut_wallet + self.cfg.margin.transfer_fee_usdt, self.cfg.margin.transfer_fee_usdt)
        rt_id = self.id_factory()
        intents = [OrderIntent(Market.SPOT, Side.BUY, rt.spot_buy_qty), OrderIntent(Market.PERP, Side.SELL, qty)]
        await self._execute(intents, kind="entry", reason=decision.reason, interval_t=t, first=Market(self.cfg.execution.entry_first_leg),
                            decision_id=decision_id, round_trip_id=rt_id)
        ss = self.strategy_state
        ss.intervals_held, ss.round_trip_id, ss.entry_decision_id, ss.intervals_since_exit = 0, rt_id, decision_id, None
        with self.db.tx():
            self.tracker.open_round_trip(round_trip_id=rt_id, entry_ts_ms=now, decision_id=decision_id, decision=decision,
                                         inputs=inputs, notional_usdt=inputs.notional_usdt, equity_before_usdt=val.equity_usdt)
            self._persist()

    async def _execute_exit(self, *, kind: str, reason: str, decision_id: str | None, interval_t: int) -> None:
        p, rules = self.portfolio, self.rules
        intents = []
        if p.perp_qty:
            intents.append(OrderIntent(Market.PERP, Side.BUY if p.perp_qty < 0 else Side.SELL, abs(p.perp_qty)))
        spot_qty = round_down(p.spot_btc, rules.spot_qty_step)
        mid = self.spot_feed.book.mid() or 0.0
        if spot_qty > 0 and spot_qty * mid >= rules.spot_min_notional:
            intents.append(OrderIntent(Market.SPOT, Side.SELL, spot_qty))
        ss = self.strategy_state
        if intents:
            await self._execute(intents, kind=kind, reason=reason, interval_t=interval_t,
                                first=Market(self.cfg.execution.exit_first_leg), decision_id=decision_id, round_trip_id=ss.round_trip_id)
        if p.fut_wallet > self.cfg.margin.transfer_fee_usdt:
            p.transfer_futures_to_spot(p.fut_wallet, self.cfg.margin.transfer_fee_usdt)
        with self.db.tx():
            if ss.round_trip_id:
                view = self._view(self.clock.now_ms())
                val = p.value(view.spot_mid, view.mark.mark_price) if view else None
                summary = self.tracker.close_round_trip(round_trip_id=ss.round_trip_id, exit_ts_ms=self.clock.now_ms(),
                                                        equity_after_usdt=val.equity_usdt if val else p.spot_usdt, exit_reason=reason)
                self.events.emit("round_trip_closed", reason, **(summary or {}))
            ss.round_trip_id, ss.entry_decision_id, ss.pending_exit = None, None, None
            ss.intervals_held, ss.intervals_since_exit = 0, 0
            self._persist()

    async def _maybe_rebalance(self, now: int, view: MarketView) -> None:
        p = self.portfolio
        if not p.perp_qty or self.risk_state.halted or self.strategy_state.pending_exit:
            return
        if now - self._last["rebalance"] < self.cfg.rebalance.check_interval_s * MS_PER_S:
            return
        self._last["rebalance"] = now
        notional = abs(p.perp_qty) * view.mark.mark_price
        intent, why = rebalance_intent(p.net_delta_btc, notional, view.spot_mid, self.cfg.rebalance, self.cfg.fees, self.rules, p.spot_btc)
        if intent is None:
            return
        await self._execute([intent], kind="rebalance", reason=why, interval_t=view.mark.next_funding_time_ms,
                            first=intent.market, decision_id=None, round_trip_id=self.strategy_state.round_trip_id)

    # ==== execution ================================================================================
    async def _execute(self, intents: list[OrderIntent], *, kind: str, reason: str, interval_t: int, first: Market,
                       decision_id: str | None, round_trip_id: str | None = None) -> TradeResult:
        async with self.trade_lock:
            p = self.portfolio
            mid_before = self.spot_feed.book.mid()
            if mid_before is not None:
                p.mark_delta(mid_before)
            trade = await self.executor.execute(intents, kind=kind, reason=reason, interval_funding_time_ms=interval_t, first_market=first)
            with self.db.tx():
                for leg in trade.legs:
                    p.apply_fill(leg)
                p.add_leg_risk(trade.leg_risk_usdt)
                mid_after = self.spot_feed.book.mid()
                if mid_after is not None:
                    p.mark_delta(mid_after)
                self.db.add_trade(trade, decision_id, round_trip_id)
                for s in trade.snapshots:
                    self.db.add_snapshot(s, self.cfg.execution.snapshot_levels_stored)
                self._persist()
            for leg in trade.legs:
                self.fills_log.write({**leg.to_dict(), "kind": kind, "reason": reason, "decision_id": decision_id, "round_trip_id": round_trip_id})
            self.events.emit(
                "trade",
                f"{kind}: " + ", ".join(f"{lg.side.value} {lg.qty} {lg.market.value} @ {lg.vwap:.2f}" for lg in trade.legs),
                trade_id=trade.trade_id, fees_usdt=trade.fees_usdt, slippage_usdt=trade.slippage_usdt,
                leg_risk_usdt=trade.leg_risk_usdt, predicted_cost_usdt=trade.predicted_cost_usdt,
            )
            return trade

    # ==== periodic outputs ===========================================================================
    def _periodic(self, now: int, view: MarketView | None, fr: FreshnessReport) -> None:
        r = self.cfg.reports
        if view is not None and now - self._last["equity"] >= r.equity_sample_interval_s * MS_PER_S and self.fx_feed.latest is not None:
            self._last["equity"] = now
            self._sample_equity(now, view)
        if now - self._last["status"] >= r.status_write_interval_s * MS_PER_S:
            self._last["status"] = now
            self.last_status = self.status_snapshot(now, view, fr)
            self.db.set_kv("status", self.last_status, self.now_local())
            if r.console_status_interval_s and now - self._last["console"] >= r.console_status_interval_s * MS_PER_S:
                self._last["console"] = now
                from carrybot.reports.status import render_status

                print(render_status(self.last_status, self.cfg), flush=True)
        self._maybe_daily_report(now)

    def _sample_equity(self, now: int, view: MarketView) -> None:
        p = self.portfolio
        val = p.value(view.spot_mid, view.mark.mark_price)
        aud = self._aud(val, view)
        m = self._margin(view) if p.perp_qty else None
        self.db.add_equity(
            {
                "ts_ms": now, "equity_usdt": val.equity_usdt, "equity_aud": aud.equity_aud_mtm, "fx_mid": aud.fx_mid,
                "strategy_pnl_aud": aud.strategy_pnl_aud, "net_pnl_aud": aud.net_pnl_aud_mtm,
                "net_pnl_aud_unwound": aud.net_pnl_aud_if_unwound, "funding_usdt": val.funding_usdt,
                "costs_usdt": val.costs_usdt, "basis_pnl_usdt": val.basis_pnl_usdt, "delta_pnl_usdt": val.delta_pnl_usdt,
                "margin_ratio": m.margin_ratio if m else 0.0, "net_delta_pct": val.net_delta_pct,
                "in_position": self.holding, "risk_free_aud": aud.risk_free_aud,
            }
        )

    def _maybe_daily_report(self, now: int) -> None:
        tz = ZoneInfo(self.cfg.reports.timezone)
        local_dt = datetime.fromtimestamp(now / MS_PER_S, tz)
        today = local_dt.date().isoformat()
        if local_dt.hour < self.cfg.reports.daily_report_hour or self.engine_state.last_daily_report_date == today:
            return
        self.engine_state.last_daily_report_date = today
        self.db.set_kv("engine_state", dataclasses.asdict(self.engine_state))
        try:
            from carrybot.reports.daily import write_daily_report

            path = write_daily_report(self.db, self.cfg, now_ms=now)
            self.events.emit("daily_report", f"wrote {path}")
        except Exception as exc:
            self.events.emit("daily_report", "daily report failed", level="ERROR", error=repr(exc))

    def status_snapshot(self, now: int, view: MarketView | None, fr: FreshnessReport) -> dict[str, Any]:
        p = self.portfolio
        out: dict[str, Any] = {
            "ts_ms": now,
            "mode": "PAPER TRADING (simulation only; no orders are sent)",
            "venue": self.adapter.venue,
            "fresh": fr.ok,
            "fx_fresh": fr.fx_ok,
            "stale_reasons": fr.reasons,
            "feed_ages_s": fr.ages_s,
            "clock_offset_ms": self.clock.offset_ms,
            "clock_rtt_ms": self.clock.rtt_ms,
            "halted": self.risk_state.halted,
            "halt_reason": self.risk_state.halt_reason,
            "strategy": self.strategy_state.to_dict(),
            "programme": self.programme,
            "feed_health": {h.name: h.to_dict() for h in (self.spot_feed.health, self.perp_feed.health, self.mark_feed.health, self.fx_feed.health)},
        }
        if p is None or view is None:
            return out
        val = p.value(view.spot_mid, view.mark.mark_price)
        trailing = [r["rate"] for r in self.db.recent_settled_rates(self.cfg.strategy.trailing_settled_n, before_ms=view.mark.next_funding_time_ms)]
        rates = estimate_rates(view.mark.predicted_funding_rate, trailing, self.cfg.strategy)
        out.update(
            {
                "spot": {"btc": p.spot_btc, "usdt": p.spot_usdt, "mid": view.spot_mid, "bid": view.spot_bid, "ask": view.spot_ask, "value_usdt": val.spot_value_usdt},
                "perp": {"qty": p.perp_qty, "entry": p.perp_entry, "mark": view.mark.mark_price, "mid": view.perp_mid, "upnl_usdt": val.upnl_usdt,
                         "wallet_usdt": p.fut_wallet, "notional_usdt": val.notional_usdt},
                "net_delta": {"btc": val.net_delta_btc, "usdt": val.net_delta_usdt, "pct_of_notional": val.net_delta_pct, "threshold_pct": self.cfg.rebalance.threshold_pct},
                "basis_pct": view.basis_pct,
                "funding": {"next_funding_time_ms": view.mark.next_funding_time_ms, "predicted_rate": view.mark.predicted_funding_rate,
                            "trailing_mean": rates.trailing_mean, "expected_rate": rates.conservative, "trailing_n": len(trailing)},
                "pnl_usdt": {"equity": val.equity_usdt, "initial": p.initial_usdt, "total": val.total_pnl_usdt, "funding": val.funding_usdt,
                             "costs": val.costs_usdt, "fees_spot": p.cum_fees_spot, "fees_perp": p.cum_fees_perp,
                             "spread_impact": p.cum_spread_impact, "latency": p.cum_latency, "leg_risk": p.cum_leg_risk,
                             "transfer_fees": p.cum_transfer_fees, "liquidation_fees": p.cum_liquidation_fees,
                             "basis": val.basis_pnl_usdt, "delta": val.delta_pnl_usdt},
            }
        )
        if p.perp_qty:
            m = self._margin(view)
            out["margin"] = {"margin_balance": m.margin_balance, "maintenance": m.maintenance, "ratio_pct": m.margin_ratio * PCT,
                             "liq_price": m.liquidation_price, "liq_distance_pct": m.liq_distance_pct, "leverage": self.cfg.position.leverage}
        if self.fx_feed.latest is not None and self.programme:
            aud = self._aud(val, view)
            out["aud"] = dataclasses.asdict(aud)
            out["onramp_cost_aud"] = self.programme.get("onramp_cost_aud")
        return out
