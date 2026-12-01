"""Order-book walking (live) and the synthetic book used by the backtest."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from carrybot.config import BPS
from carrybot.models import BookSnapshot, Level, Market, Side

QTY_EPS = 1e-12


@dataclass(frozen=True)
class WalkResult:
    vwap: float
    filled_qty: float  # visible-book fill (before any thin-book remainder)
    unfilled_qty: float  # remainder the visible book could not absorb
    worst_price: float
    levels_used: int

    @property
    def thin(self) -> bool:
        return self.unfilled_qty > QTY_EPS


def walk_levels(levels: Sequence[Level], qty: float, side: Side, thin_penalty_bps: float) -> WalkResult:
    """Fill `qty` against price levels best-first (asks for buys, bids for sells).

    If the visible book is too thin, the remainder is assumed to fill at the
    worst visible price moved adversely by `thin_penalty_bps`.
    """
    if qty <= 0:
        raise ValueError("qty must be positive")
    if not levels:
        raise ValueError("cannot fill against an empty book side")
    remaining = qty
    cost = 0.0
    used = 0
    worst = levels[0][0]
    for price, size in levels:
        if remaining <= QTY_EPS:
            break
        take = min(size, remaining)
        cost += take * price
        remaining -= take
        worst = price
        used += 1
    filled = qty - max(remaining, 0.0)
    unfilled = max(remaining, 0.0)
    if unfilled > QTY_EPS:
        penalty_price = worst * (1.0 + side.sign * thin_penalty_bps / BPS)
        cost += unfilled * penalty_price
        worst = penalty_price
    return WalkResult(vwap=cost / qty, filled_qty=filled, unfilled_qty=unfilled, worst_price=worst, levels_used=used)


def walk_book(snap: BookSnapshot, side: Side, qty: float, thin_penalty_bps: float) -> WalkResult:
    levels = snap.asks if side is Side.BUY else snap.bids
    return walk_levels(levels, qty, side, thin_penalty_bps)


def slippage_cost(side: Side, vwap: float, reference: float, qty: float) -> float:
    """Execution cost vs a reference price (positive = cost)."""
    return side.sign * (vwap - reference) * qty


def synthetic_snapshot(
    venue: str,
    market: Market,
    symbol: str,
    reference_price: float,
    half_spread_bps: float,
    extra_slippage_bps: float,
    ts_ms: int,
) -> BookSnapshot:
    """A one-level, unlimited-depth book around `reference_price` (backtest only).

    No historical order books exist, so every fill pays (assumed half-spread +
    extra slippage) relative to the reference mid. Walking this book with the
    same code as live gives exactly that conservative cost.
    """
    offset = (half_spread_bps + extra_slippage_bps) / BPS
    deep = math.inf
    return BookSnapshot(
        venue=venue,
        market=market,
        symbol=symbol,
        update_id=ts_ms,
        exch_ts_ms=ts_ms,
        local_ts_ms=ts_ms,
        server_ts_ms=ts_ms,
        bids=((reference_price * (1.0 - offset), deep),),
        asks=((reference_price * (1.0 + offset), deep),),
    )
