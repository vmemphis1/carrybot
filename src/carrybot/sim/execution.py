"""Simulated market-order execution (no orders are ever sent anywhere).

Timeline of a two-leg trade decided at server time t0:
  t1 = t0 + latency_ms                      first leg fills against the book AT t1
  sequential: t2 = t1 + leg_gap_ms + latency_ms   (wait for fill, then send leg 2)
  concurrent: t2 = t1 + leg_gap_ms               (both sent at t0; matching skew)
Each fill walks the book snapshot taken at its own fill time, never the
decision-time book. Leg risk is the second leg's adverse mid move between t1
and t2, recorded per trade.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from carrybot.config import Config
from carrybot.costs.fees import compute_fee
from carrybot.costs.slippage import slippage_cost, walk_book
from carrybot.models import BookSnapshot, LegFill, Market, OrderIntent, TradeResult
from carrybot.timeutil import MS_PER_S


class BookSource(Protocol):
    def snapshot(self, market: Market) -> BookSnapshot: ...

    def book_age_ms(self, market: Market) -> int: ...


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def simulate_leg(
    intent: OrderIntent,
    *,
    trade_id: str,
    fill_id: str,
    leg_index: int,
    decision_snap: BookSnapshot,
    fill_snap: BookSnapshot,
    decision_ts_ms: int,
    fill_ts_ms: int,
    cfg: Config,
    book_age_ms: int,
    liquidity: str | None = None,
) -> LegFill:
    """Pure fill computation: predicted (decision book) vs realised (fill-time book)."""
    thin_bps = cfg.execution.thin_book_penalty_bps
    predicted = walk_book(decision_snap, intent.side, intent.qty, thin_bps)
    realised = walk_book(fill_snap, intent.side, intent.qty, thin_bps)
    decision_mid = decision_snap.mid
    fill_mid = fill_snap.mid
    if decision_mid is None or fill_mid is None:
        raise ValueError("cannot simulate a fill against a one-sided book")
    fee = compute_fee(cfg.fees, intent.market, intent.side, intent.qty, realised.vwap, liquidity)
    predicted_fee = compute_fee(cfg.fees, intent.market, intent.side, intent.qty, predicted.vwap, liquidity)
    return LegFill(
        fill_id=fill_id,
        trade_id=trade_id,
        market=intent.market,
        side=intent.side,
        qty=intent.qty,
        vwap=realised.vwap,
        decision_ts_ms=decision_ts_ms,
        fill_ts_ms=fill_ts_ms,
        decision_mid=decision_mid,
        fill_mid=fill_mid,
        predicted_vwap=predicted.vwap,
        fee_asset=fee.asset,
        fee_amount=fee.amount,
        fee_usdt=fee.usdt,
        predicted_fee_usdt=predicted_fee.usdt,
        spread_impact_usdt=slippage_cost(intent.side, realised.vwap, fill_mid, intent.qty),
        latency_usdt=slippage_cost(intent.side, fill_mid, decision_mid, intent.qty),
        predicted_slippage_usdt=slippage_cost(intent.side, predicted.vwap, decision_mid, intent.qty),
        levels_used=realised.levels_used,
        thin_book=realised.thin,
        stale_book=book_age_ms > cfg.feeds.max_staleness_s * MS_PER_S,
        book_age_ms=book_age_ms,
        snapshot_ref=fill_snap.reference(),
        decision_snapshot_ref=decision_snap.reference(),
        leg_index=leg_index,
    )


def leg_risk_cost(second: LegFill, second_mid_at_first_fill: float) -> float:
    """Adverse move of the second leg's market between the two fill times (cost > 0)."""
    return slippage_cost(second.side, second.fill_mid, second_mid_at_first_fill, second.qty)


def order_legs(intents: list[OrderIntent], first: Market) -> list[OrderIntent]:
    return sorted(intents, key=lambda i: 0 if i.market is first else 1)


class PaperExecutor:
    """Live-paper executor: waits the configured latency, then fills on the then-current book."""

    def __init__(
        self,
        books: BookSource,
        server_now_ms: Callable[[], int],
        cfg: Config,
        sleep: Callable[[float], Any] = asyncio.sleep,
        id_factory: Callable[[], str] = new_id,
    ):
        self.books = books
        self.server_now_ms = server_now_ms
        self.cfg = cfg
        self.sleep = sleep
        self.id_factory = id_factory

    async def execute(
        self,
        intents: list[OrderIntent],
        *,
        kind: str,
        reason: str,
        interval_funding_time_ms: int,
        first_market: Market,
    ) -> TradeResult:
        if not intents:
            raise ValueError("no legs to execute")
        ex = self.cfg.execution
        legs = order_legs(intents, first_market)
        trade_id = self.id_factory()
        t0 = self.server_now_ms()
        decision_snaps = {i.market: self.books.snapshot(i.market) for i in legs}
        result = TradeResult(trade_id=trade_id, kind=kind, reason=reason, decision_ts_ms=t0, interval_funding_time_ms=interval_funding_time_ms)
        snapshots: list[BookSnapshot] = list(decision_snaps.values())

        await self.sleep(ex.latency_ms / MS_PER_S)
        other_mid_at_first: float | None = None
        for idx, intent in enumerate(legs):
            if idx == 1:
                gap = ex.leg_gap_ms + (ex.latency_ms if ex.leg_mode == "sequential" else 0)
                await self.sleep(gap / MS_PER_S)
            fill_snap = self.books.snapshot(intent.market)
            if idx == 0 and len(legs) > 1:
                other_mid_at_first = self.books.snapshot(legs[1].market).mid
            snapshots.append(fill_snap)
            fill = simulate_leg(
                intent,
                trade_id=trade_id,
                fill_id=self.id_factory(),
                leg_index=idx,
                decision_snap=decision_snaps[intent.market],
                fill_snap=fill_snap,
                decision_ts_ms=t0,
                fill_ts_ms=self.server_now_ms(),
                cfg=self.cfg,
                book_age_ms=self.books.book_age_ms(intent.market),
            )
            result.legs.append(fill)
        if len(result.legs) > 1 and other_mid_at_first is not None:
            result.leg_risk_usdt = leg_risk_cost(result.legs[1], other_mid_at_first)
        result.snapshots = snapshots
        return result
